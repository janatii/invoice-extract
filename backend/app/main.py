"""FastAPI app: upload -> stage 1 checks -> Kafka job -> workers run stages 2-5 -> PostgreSQL/SQLite.

Review flow: invoices that fail verification land in `needs_review`. Reviewers correct fields
(each change is stored in `corrections`, model value next to the human value, for evaluation and
fine-tuning), the checks re-run on save, and Approve marks the invoice `validated`.

This service is the extraction engine only: no users, plans or web pages. A front end (the `web/`
project, or any client on an on-premise install) calls it over HTTP:
  - BACKEND_API_KEY set -> every /api call needs `X-API-Key: <key>` (or `Authorization: Bearer <key>`).
  - `X-Review-Policy: auto|always|never` on an upload decides whether its invoices wait for a human
    approval (see app/webhooks.py); validated invoices are POSTed to the `webhook_url` setting.
  - `X-Owner: <opaque id>` scopes a call to one tenant: uploads are tagged with it, and lists, counts,
    duplicates and single-invoice calls only see that tenant's rows. Without it a call sees everything
    (admin tools, or an install used without accounts).
"""
import base64
import hmac
import logging
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pymupdf
from fastapi import Body, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from prometheus_client import make_asgi_app

from . import config, db, ingest, kafka_queue, metrics, verification, webhooks
from .schema import INVOICE_SCHEMA, diff, flatten, normalize
from .storage import storage
from .worker import WorkerPool

API_KEY = os.getenv("BACKEND_API_KEY", "").strip()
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


app = FastAPI(title="Invoice Extract engine", lifespan=lifespan)
app.mount("/metrics", make_asgi_app())


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """With BACKEND_API_KEY set, /api/* answers only callers that present it."""
    if API_KEY and request.url.path.startswith("/api/"):
        given = request.headers.get("x-api-key") or ""
        auth = request.headers.get("authorization", "")
        if not given and auth.lower().startswith("bearer "):
            given = auth[7:].strip()
        if not hmac.compare_digest(given.encode(), API_KEY.encode()):
            return JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)
    return await call_next(request)


def _owner(x_owner: str | None) -> str | None:
    return (x_owner or "").strip() or None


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
def extract_invoices(files: list[UploadFile] = File(...), allow_duplicates: bool = False,
                     x_owner: str | None = Header(None), x_review_policy: str | None = Header(None)):
    """Validate and store each file, then queue one job each. Returns at once; poll for results."""
    owner = _owner(x_owner)
    policy = webhooks.normalize_policy(x_review_policy)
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
        dup = None if allow_duplicates else db.find_by_sha256(info.sha256, owner)
        if dup:
            metrics.UPLOADS.labels("duplicate").inc()
            results.append({"filename": name, "status": "duplicate", "duplicate_of": dup["id"],
                            "error": f"Same file already uploaded as #{dup['id']} ({dup['filename']})"})
            continue
        key = f"{uuid.uuid4().hex}{info.ext}"
        storage.put(key, data)
        iid = db.insert_invoice(name, key, info.mime, sha256=info.sha256, page_count=info.page_count,
                                meta=info.meta, owner=owner, review_policy=policy)
        jobs[iid] = db.job_id(iid)
        metrics.UPLOADS.labels("accepted").inc()
        results.append({"id": iid})
    _enqueue(jobs)
    return [db.get_invoice(r["id"]) if "id" in r else r for r in results]


# ---------------------------------------------------------------- invoices

@app.get("/api/invoices")
def list_invoices(q: str | None = None, status: str | None = None, limit: int = 200, offset: int = 0,
                  ids: str | None = None, x_owner: str | None = Header(None)):
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    return db.list_invoices(q, limit, offset, id_list, status, owner=_owner(x_owner))


@app.get("/api/counts")
def counts(x_owner: str | None = Header(None)):
    """Invoices per status (the caller's tenant only when X-Owner is sent)."""
    return db.status_counts(_owner(x_owner))


def _get(invoice_id: int, x_owner: str | None = None) -> dict:
    """The invoice, or 404 when it doesn't exist or belongs to another tenant."""
    inv = db.get_invoice(invoice_id)
    owner = _owner(x_owner)
    if not inv or (owner is not None and (inv.get("owner") or None) != owner):
        raise HTTPException(404, "Not found")
    return inv


def _pdf_path(inv: dict) -> Path | None:
    if inv["mime_type"] != "application/pdf" or not storage.exists(inv["image_path"]):
        return None
    return storage.path(inv["image_path"])


@app.get("/api/invoices/{invoice_id}")
def get_invoice(invoice_id: int, x_owner: str | None = Header(None)):
    inv = _get(invoice_id, x_owner)
    if inv.get("page_count") is None and _pdf_path(inv):
        try:
            with pymupdf.open(_pdf_path(inv)) as doc:
                inv["page_count"] = doc.page_count
        except Exception:
            inv["page_count"] = 0
    return inv


@app.get("/api/invoices/{invoice_id}/page/{number}")
def invoice_page(invoice_id: int, number: int, dpi: int = 110, x_owner: str | None = Header(None)):
    """PNG render of one PDF page (mobile browsers often can't show PDFs inline)."""
    pdf = _pdf_path(_get(invoice_id, x_owner))
    if not pdf:
        raise HTTPException(404, "Not a PDF")
    with pymupdf.open(pdf) as doc:
        if not 1 <= number <= doc.page_count:
            raise HTTPException(404, "No such page")
        png = doc[number - 1].get_pixmap(dpi=max(50, min(dpi, 200))).tobytes("png")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/invoices/{invoice_id}/image")
def invoice_image(invoice_id: int, x_owner: str | None = Header(None)):
    inv = _get(invoice_id, x_owner)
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
def update_invoice(request: Request, invoice_id: int, body: dict = Body(...),
                   x_owner: str | None = Header(None)):
    """Save reviewer edits: {"data": {...}} (or the bare invoice JSON). Checks re-run; changes are logged."""
    inv = _get(invoice_id, x_owner)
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
    status = webhooks.apply_policy(validation["status"], inv.get("review_policy"))
    db.update_data(invoice_id, data, validation, status, changes, _reviewer(request))
    if changes:
        metrics.REVIEWS.labels("edit").inc()
    if status == "validated" and inv["status"] != "validated":
        webhooks.invoice_validated(invoice_id)
    return db.get_invoice(invoice_id)


@app.post("/api/invoices/{invoice_id}/approve")
def approve_invoice(request: Request, invoice_id: int, x_owner: str | None = Header(None)):
    inv = _get(invoice_id, x_owner)
    if inv["status"] in PENDING or not inv.get("data"):
        raise HTTPException(409, "Nothing to approve yet")
    db.approve(invoice_id, _reviewer(request))
    metrics.REVIEWS.labels("approve").inc()
    if inv["status"] != "validated":
        webhooks.invoice_validated(invoice_id)
    return db.get_invoice(invoice_id)


@app.post("/api/invoices/{invoice_id}/reextract", status_code=202)
def reextract(invoice_id: int, x_owner: str | None = Header(None)):
    inv = _get(invoice_id, x_owner)
    if not storage.exists(inv["image_path"]):
        raise HTTPException(410, "File is missing")
    _enqueue({invoice_id: db.new_job(invoice_id)})
    return db.get_invoice(invoice_id)


@app.delete("/api/invoices/{invoice_id}")
def delete_invoice(invoice_id: int, x_owner: str | None = Header(None)):
    _get(invoice_id, x_owner)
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


@app.get("/health")
def health():
    """Liveness for Docker and the front end (no API key needed)."""
    return {"ok": True, "database": "postgresql" if db.PG else "sqlite"}
