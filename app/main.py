"""FastAPI app: upload invoice images -> Kafka job queue -> workers run the AI model -> SQLite."""
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, File, HTTPException, UploadFile
import pymupdf
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config, db, kafka_queue
from .schema import INVOICE_SCHEMA
from .worker import WorkerPool

STATIC = Path(__file__).resolve().parent / "static"
ALLOWED = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/bmp", "image/tiff", "application/pdf"}
MAX_UPLOAD = 25 * 1024 * 1024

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


def _enqueue(ids: list[int]) -> None:
    """Queue jobs; record queue failures on the invoice so they don't sit in 'queued' forever."""
    for iid, err in kafka_queue.enqueue(ids).items():
        if err:
            db.save_result(iid, status="error", data=None, error=err, provider=None, model=None,
                           duration_ms=0, raw_output=None, input_tokens=None, output_tokens=None)


@app.post("/api/extract", status_code=202)
def extract_invoices(files: list[UploadFile] = File(...)):
    """Store the images and queue one extraction job each. Returns immediately; poll for results."""
    results, ids = [], []
    for f in files:
        data = f.file.read(MAX_UPLOAD + 1)
        # Trust the bytes over the browser's MIME type for PDFs (some send application/octet-stream).
        ctype = "application/pdf" if data[:5] == b"%PDF-" else f.content_type
        if ctype not in ALLOWED:
            results.append({"filename": f.filename, "status": "error", "error": f"Unsupported type {ctype}"})
            continue
        if len(data) > MAX_UPLOAD:
            results.append({"filename": f.filename, "status": "error", "error": "File larger than 25 MB"})
            continue
        ext = Path(f.filename or "").suffix.lower() or (".pdf" if ctype == "application/pdf" else ".img")
        name = f"{uuid.uuid4().hex}{ext}"
        (db.UPLOAD_DIR / name).write_bytes(data)
        iid = db.insert_invoice(f.filename or name, name, ctype)
        ids.append(iid)
        results.append({"id": iid})
    _enqueue(ids)
    return [db.get_invoice(r["id"]) if "id" in r else r for r in results]


@app.get("/api/invoices")
def list_invoices(q: str | None = None, limit: int = 200, offset: int = 0, ids: str | None = None):
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    return db.list_invoices(q, limit, offset, id_list)


def _pdf_path(inv: dict) -> Path | None:
    path = db.UPLOAD_DIR / inv["image_path"]
    return path if inv["mime_type"] == "application/pdf" and path.exists() else None


@app.get("/api/invoices/{invoice_id}")
def get_invoice(invoice_id: int):
    inv = db.get_invoice(invoice_id)
    if not inv:
        raise HTTPException(404, "Not found")
    pdf = _pdf_path(inv)
    if pdf:
        try:
            with pymupdf.open(pdf) as doc:
                inv["page_count"] = doc.page_count
        except Exception:
            inv["page_count"] = 0
    return inv


@app.get("/api/invoices/{invoice_id}/page/{number}")
def invoice_page(invoice_id: int, number: int, dpi: int = 110):
    """PNG render of one PDF page: mobile browsers often can't show PDFs inline."""
    inv = db.get_invoice(invoice_id)
    pdf = _pdf_path(inv) if inv else None
    if not pdf:
        raise HTTPException(404, "Not a PDF")
    with pymupdf.open(pdf) as doc:
        if not 1 <= number <= doc.page_count:
            raise HTTPException(404, "No such page")
        png = doc[number - 1].get_pixmap(dpi=max(50, min(dpi, 200))).tobytes("png")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@app.put("/api/invoices/{invoice_id}")
def update_invoice(invoice_id: int, data: dict = Body(...)):
    if not db.get_invoice(invoice_id):
        raise HTTPException(404, "Not found")
    db.update_data(invoice_id, data)
    return db.get_invoice(invoice_id)


@app.post("/api/invoices/{invoice_id}/reextract", status_code=202)
def reextract(invoice_id: int):
    inv = db.get_invoice(invoice_id)
    if not inv:
        raise HTTPException(404, "Not found")
    if not (db.UPLOAD_DIR / inv["image_path"]).exists():
        raise HTTPException(410, "Image file is missing")
    db.set_status(invoice_id, "queued")
    _enqueue([invoice_id])
    return db.get_invoice(invoice_id)


@app.delete("/api/invoices/{invoice_id}")
def delete_invoice(invoice_id: int):
    image = db.delete_invoice(invoice_id)
    if image is None:
        raise HTTPException(404, "Not found")
    (db.UPLOAD_DIR / image).unlink(missing_ok=True)
    return {"deleted": invoice_id}


@app.get("/api/invoices/{invoice_id}/image")
def invoice_image(invoice_id: int):
    inv = db.get_invoice(invoice_id)
    if not inv:
        raise HTTPException(404, "Not found")
    path = db.UPLOAD_DIR / inv["image_path"]
    if not path.exists():
        raise HTTPException(410, "Image file is missing")
    return FileResponse(path, media_type=inv["mime_type"])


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
        "kafka": {"bootstrap": cfg["kafka_bootstrap_servers"], "topic": cfg["kafka_topic"],
                  **kafka_queue.health()},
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
