"""FastAPI app: upload -> stage 1 checks -> Kafka job -> workers run stages 2-5 -> PostgreSQL/SQLite.

Review flow: invoices that fail verification land in `needs_review`. Reviewers correct fields
(each change is stored in `corrections`, model value next to the human value, for evaluation and
fine-tuning), the checks re-run on save, and Approve marks the invoice `validated`.
"""
import base64
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pymupdf
from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import make_asgi_app

from . import config, db, ingest, kafka_queue, metrics, verification
from .schema import INVOICE_SCHEMA, diff, flatten, normalize
from .storage import storage
from .worker import WorkerPool

STATIC = Path(__file__).resolve().parent / "static"
MAX_UPLOAD = 25 * 1024 * 1024
PENDING = {"queued", "processing"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
pool: WorkerPool | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global pool
    db.init()
    if config.EMBEDDED_WORKERS:
        pool = WorkerPool()
        pool.start()
    yield
    if pool:
        pool.stop()


app = FastAPI(title="Invoice Extract", lifespan=lifespan)
app.mount("/metrics", make_asgi_app())


def _reviewer(request: Request) -> str | None:
    """Who is reviewing: proxy-provided user, else the HTTP basic-auth user (NPM access list)."""
    user = request.headers.get("x-forwarded-user") or request.headers.get("remote-user")
    auth = request.headers.get("authorization", "")
    if not user and auth.lower().startswith("basic "):
        try:
            user = base64.b64decode(auth[6:]).decode("utf-8", "replace").split(":", 1)[0]
        except Exception:
            user = None
    return user or None


def _enqueue(jobs: dict[int, str]) -> None:
    """Queue jobs; record queue failures on the invoice so they don't sit in 'queued' forever."""
    if not jobs:
        return
    for iid, err in kafka_queue.enqueue(jobs).items():
        if err:
            db.set_status(iid, "error", err)


# ---------------------------------------------------------------- stage 1: ingestion

@app.post("/api/extract", status_code=202)
def extract_invoices(files: list[UploadFile] = File(...), allow_duplicates: bool = False):
    """Validate and store each file, then queue one job each. Returns at once; poll for results."""
    cfg = config.load()
    max_pages = int(cfg.get("pdf_max_pages") or 20)
    results, jobs = [], {}
    for f in files:
        name = f.filename or "upload"
        data = f.file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            metrics.UPLOADS.labels("rejected").inc()
            results.append({"filename": name, "status": "rejected", "error": "File larger than 25 MB"})
            continue
        try:
            info = ingest.inspect(data, max_pages)
        except ingest.IngestError as e:
            metrics.UPLOADS.labels("rejected").inc()
            results.append({"filename": name, "status": "rejected", "error": str(e)})
            continue
        dup = None if allow_duplicates else db.find_by_sha256(info.sha256)
        if dup:
            metrics.UPLOADS.labels("duplicate").inc()
            results.append({"filename": name, "status": "duplicate", "duplicate_of": dup["id"],
                            "error": f"Same file already uploaded as #{dup['id']} ({dup['filename']})"})
            continue
        key = f"{uuid.uuid4().hex}{info.ext}"
        storage.put(key, data)
        iid = db.insert_invoice(name, key, info.mime, sha256=info.sha256, page_count=info.page_count, meta=info.meta)
        jobs[iid] = db.job_id(iid)
        metrics.UPLOADS.labels("accepted").inc()
        results.append({"id": iid})
    _enqueue(jobs)
    return [db.get_invoice(r["id"]) if "id" in r else r for r in results]


# ---------------------------------------------------------------- invoices

@app.get("/api/invoices")
def list_invoices(q: str | None = None, status: str | None = None, limit: int = 200, offset: int = 0,
                  ids: str | None = None):
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    return db.list_invoices(q, limit, offset, id_list, status)


def _get(invoice_id: int) -> dict:
    inv = db.get_invoice(invoice_id)
    if not inv:
        raise HTTPException(404, "Not found")
    return inv


def _pdf_path(inv: dict) -> Path | None:
    if inv["mime_type"] != "application/pdf" or not storage.exists(inv["image_path"]):
        return None
    return storage.path(inv["image_path"])


@app.get("/api/invoices/{invoice_id}")
def get_invoice(invoice_id: int):
    inv = _get(invoice_id)
    if inv.get("page_count") is None and _pdf_path(inv):
        try:
            with pymupdf.open(_pdf_path(inv)) as doc:
                inv["page_count"] = doc.page_count
        except Exception:
            inv["page_count"] = 0
    return inv


@app.get("/api/invoices/{invoice_id}/page/{number}")
def invoice_page(invoice_id: int, number: int, dpi: int = 110):
    """PNG render of one PDF page (mobile browsers often can't show PDFs inline)."""
    pdf = _pdf_path(_get(invoice_id))
    if not pdf:
        raise HTTPException(404, "Not a PDF")
    with pymupdf.open(pdf) as doc:
        if not 1 <= number <= doc.page_count:
            raise HTTPException(404, "No such page")
        png = doc[number - 1].get_pixmap(dpi=max(50, min(dpi, 200))).tobytes("png")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/invoices/{invoice_id}/image")
def invoice_image(invoice_id: int):
    inv = _get(invoice_id)
    if not storage.exists(inv["image_path"]):
        raise HTTPException(410, "File is missing")
    return FileResponse(storage.path(inv["image_path"]), media_type=inv["mime_type"])


def _human_fields(model_data: dict | None, data: dict) -> set[str]:
    """Paths a human changed relative to the model output, incl. the item-level path for line items."""
    out = set()
    for row in diff(model_data or {}, data):
        out.add(row["field"])
        if row["field"].startswith("line_items["):
            out.add(row["field"].split("]")[0] + "]")
    return out


@app.put("/api/invoices/{invoice_id}")
def update_invoice(request: Request, invoice_id: int, body: dict = Body(...)):
    """Save reviewer edits: {"data": {...}} (or the bare invoice JSON). Checks re-run; changes are logged."""
    inv = _get(invoice_id)
    if inv["status"] in PENDING:
        raise HTTPException(409, "Extraction is still running")
    data = normalize(body["data"] if isinstance(body.get("data"), dict) else body)
    changes = diff(inv.get("data") or {}, data)
    model_flat = flatten(inv.get("model_data") or {})
    for row in changes:  # record what the model said, not the previous human value
        row["model_value"] = model_flat.get(row["field"])
    cfg = config.load()
    document = inv.get("document") or {"pages": []}
    validation = verification.verify(
        data, inv.get("sources") or {}, document, invoice_id=invoice_id, cfg=cfg,
        extra_issues=verification.quality_issues(document), human_fields=_human_fields(inv.get("model_data"), data))
    db.update_data(invoice_id, data, validation, validation["status"], changes, _reviewer(request))
    if changes:
        metrics.REVIEWS.labels("edit").inc()
    return db.get_invoice(invoice_id)


@app.post("/api/invoices/{invoice_id}/approve")
def approve_invoice(request: Request, invoice_id: int):
    inv = _get(invoice_id)
    if inv["status"] in PENDING or not inv.get("data"):
        raise HTTPException(409, "Nothing to approve yet")
    db.approve(invoice_id, _reviewer(request))
    metrics.REVIEWS.labels("approve").inc()
    return db.get_invoice(invoice_id)


@app.post("/api/invoices/{invoice_id}/reextract", status_code=202)
def reextract(invoice_id: int):
    inv = _get(invoice_id)
    if not storage.exists(inv["image_path"]):
        raise HTTPException(410, "File is missing")
    _enqueue({invoice_id: db.new_job(invoice_id)})
    return db.get_invoice(invoice_id)


@app.delete("/api/invoices/{invoice_id}")
def delete_invoice(invoice_id: int):
    key = db.delete_invoice(invoice_id)
    if key is None:
        raise HTTPException(404, "Not found")
    storage.delete(key)
    return {"deleted": invoice_id}


@app.get("/api/corrections")
def corrections(invoice_id: int | None = None, limit: int = Query(10000, le=100000)):
    """Human corrections (model value vs corrected value) for evaluation and fine-tuning datasets."""
    return db.list_corrections(invoice_id, limit)


# ---------------------------------------------------------------- queue, settings, schema

@app.get("/api/queue")
def queue_status():
    cfg = config.load()
    counts = db.status_counts()
    return {
        "workers": int(cfg["workers"]),
        "embedded": config.EMBEDDED_WORKERS,
        "pool": pool.status() if pool else None,
        "queued": counts.get("queued", 0),
        "processing": counts.get("processing", 0),
        "counts": counts,
        "kafka": {"bootstrap": cfg["kafka_bootstrap_servers"], "topic": cfg["kafka_topic"],
                  **kafka_queue.health()},
        "database": "postgresql" if db.PG else "sqlite",
    }


@app.get("/api/settings")
def get_settings():
    return config.public(config.load())


@app.put("/api/settings")
def put_settings(values: dict = Body(...)):
    config.update(values)
    return config.public(config.load())


@app.get("/api/schema")
def get_schema():
    return INVOICE_SCHEMA


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
