"""Runs one extraction job for a stored invoice (called by the Kafka workers).

Routing: the upload is split into pages (app/documents.py). Each page becomes an image part
(photos, scanned pages, scans with an OCR layer) or a text part (digital PDF pages, optionally plus
the page image).
- Local models (small, e.g. NuExtract 2B): one request per page, results merged.
- Claude: all pages in one request, so it sees the whole document at once.
"""
import time

from . import config, db
from .documents import Page, load_pages
from .providers import PROVIDERS, ExtractionError, Result, image_part, text_part
from .schema import merge_pages, normalize


def _page_parts(page: Page, cfg: dict, label: bool = False) -> list[dict]:
    max_side = int(cfg.get("max_image_side") or 2000)
    parts = []
    if label:
        parts.append(text_part(f"--- Page {page.number} ({'text layer' if page.text else 'image'}) ---"))
    if page.image is not None:
        parts.append(image_part(page.image, max_side))
    if page.text:
        parts.append(text_part(page.text))
    return parts


def run(image_bytes: bytes, mime: str, cfg: dict) -> tuple[Result, list[dict]]:
    provider = cfg.get("provider") or "openai_compatible"
    fn = PROVIDERS.get(provider)
    if not fn:
        raise ExtractionError(f"Unknown provider '{provider}'.")
    try:
        pages = load_pages(image_bytes, mime, cfg)
    except Exception as e:
        raise ExtractionError(f"Could not read file: {e}")
    summaries = [p.summary() for p in pages]

    try:
        if provider == "anthropic":
            parts = [part for p in pages for part in _page_parts(p, cfg, label=len(pages) > 1)]
            res = fn(parts, cfg)
            res.data = normalize(res.data)
            return res, summaries
        results = []
        for p in pages:
            try:
                results.append(fn(_page_parts(p, cfg), cfg))
            except ExtractionError as e:
                raise ExtractionError(f"Page {p.number}: {e}", raw=e.raw)
    except ExtractionError:
        raise
    except OSError as e:  # PIL could not decode an image
        raise ExtractionError(f"Could not read image: {e}")

    tokens = lambda attr: (sum(getattr(r, attr) or 0 for r in results)  # noqa: E731
                           if any(getattr(r, attr) is not None for r in results) else None)
    raw = results[0].raw if len(results) == 1 else "\n\n".join(
        f"--- page {p['page']} ({p['kind']}) ---\n{r.raw}" for p, r in zip(summaries, results))
    merged = Result(merge_pages([r.data for r in results]), raw, results[0].model,
                    tokens("input_tokens"), tokens("output_tokens"))
    return merged, summaries


def process_invoice(invoice_id: int) -> dict | None:
    inv = db.get_invoice(invoice_id)
    if not inv:
        return None  # deleted while queued
    cfg = config.load()
    provider = cfg["provider"]
    model = cfg["anthropic_model"] if provider == "anthropic" else cfg["openai_model"]
    db.set_status(invoice_id, "processing")
    t0 = time.perf_counter()
    elapsed = lambda: int((time.perf_counter() - t0) * 1000)  # noqa: E731
    try:
        path = db.UPLOAD_DIR / inv["image_path"]
        if not path.exists():
            raise ExtractionError("File is missing")
        res, pages = run(path.read_bytes(), inv["mime_type"], cfg)
        db.save_result(invoice_id, status="ok", data=res.data, error=None, provider=provider,
                       model=res.model, duration_ms=elapsed(), raw_output=res.raw,
                       input_tokens=res.input_tokens, output_tokens=res.output_tokens, pages=pages)
    except ExtractionError as e:
        db.save_result(invoice_id, status="error", data=None, error=str(e), provider=provider,
                       model=model, duration_ms=elapsed(), raw_output=e.raw,
                       input_tokens=None, output_tokens=None)
    except Exception as e:  # never leave a row stuck in "processing"
        db.save_result(invoice_id, status="error", data=None, error=f"Internal error: {e}",
                       provider=provider, model=model, duration_ms=elapsed(),
                       raw_output=None, input_tokens=None, output_tokens=None)
    return db.get_invoice(invoice_id)
