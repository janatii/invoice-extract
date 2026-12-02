"""Runs one invoice through stages 2-5 (called by the queue workers).

    ingestion check -> preprocessing (documents.py) -> document understanding (layout.py)
    -> extraction, two passes (header/totals, then line items in page-aware chunks)
    -> verification (verification.py) -> validated | needs_review

The model receives the id-tagged layout text plus page images and returns printed values with the
ids it read them from; this module resolves those ids to page/box evidence and normalizes values.
"""
import logging
import time

from . import config, db, ingest, layout, metrics, repair, verification, webhooks
from .documents import Page, load_pages
from .providers import PROVIDERS, ExtractionError, Result, image_part, text_part
from .schema import (DATE_FIELDS, HEADER_PROMPT, HEADER_SCHEMA, ITEM_KEYS, ITEM_NUMBERS, ITEMS_PROMPT,
                     ITEMS_SCHEMA, MONEY_FIELDS, PARTY_KEYS, TEXT_FIELDS, clean_text, currency_code,
                     currency_in_text, language_code, normalize, parse_date, to_number, to_rate)
from .storage import storage

log = logging.getLogger("invoice.extract")

HEADER_TEXT_LIMIT = 40_000   # characters of layout text in the header pass; longer docs send first/last pages
CHUNK_CHARS = 12_000         # line-item pass: pages are grouped into chunks of about this much text


class Stopped(Exception):
    """The job was superseded (re-queued or deleted) while running."""


# ---------------------------------------------------------------- model calls

def _page_images(pages: list[Page], numbers: list[int], cfg: dict, budget: int) -> list[dict]:
    """Images for the given pages: always for scans/photos, for digital pages only in text+image mode."""
    max_side = int(cfg.get("max_image_side") or 2000)
    parts, n = [], 0
    by_number = {p.number: p for p in pages}
    for num in numbers:
        p = by_number.get(num)
        if p is not None and p.image is not None and n < budget:
            parts.append(text_part(f"Image of page {p.number}:"))
            parts.append(image_part(p.image, max_side))
            n += 1
    return parts


def _call(cfg: dict, parts: list[dict], system: str, schema: dict, name: str, instruction: str,
          max_tokens: int) -> Result:
    fn = PROVIDERS.get(cfg.get("provider") or "openai_compatible")
    if not fn:
        raise ExtractionError(f"Unknown provider '{cfg.get('provider')}'.")
    return fn(parts, cfg, system=system, schema=schema, name=name, instruction=instruction, max_tokens=max_tokens)


def _chunks(document: dict) -> list[list[int]]:
    groups, cur, size = [], [], 0
    for pg in document["pages"]:
        n = len(layout.prompt_text(document, [pg["page"]]))
        if cur and size + n > CHUNK_CHARS:
            groups.append(cur)
            cur, size = [], 0
        cur.append(pg["page"])
        size += n
    if cur:
        groups.append(cur)
    return groups


def header_pass(pages: list[Page], document: dict, cfg: dict) -> Result:
    """Pass 1: header and totals. Header fields sit on the first page, totals on the last."""
    budget = int(cfg.get("max_images_per_request") or 4)
    max_tokens = int(cfg.get("openai_max_tokens") or 8192)
    numbers = [p.number for p in pages]
    head_pages = numbers if len(layout.prompt_text(document)) <= HEADER_TEXT_LIMIT else sorted({numbers[0], numbers[-1]})
    img_pages = sorted({numbers[0], numbers[-1]}) + [n for n in numbers if n not in (numbers[0], numbers[-1])]
    parts = _page_images(pages, img_pages, cfg, budget)
    parts.append(text_part("DOCUMENT\n" + layout.prompt_text(document, head_pages)))
    return _call(cfg, parts, HEADER_PROMPT, HEADER_SCHEMA, "invoice_header",
                 "Extract the invoice header, parties, tax summary and totals.", min(max_tokens, 6144))


def items_pass(pages: list[Page], document: dict, cfg: dict, group: list[int], i: int, total: int) -> Result:
    """Pass 2: line items of one page-aware chunk."""
    budget = int(cfg.get("max_images_per_request") or 4)
    max_tokens = int(cfg.get("openai_max_tokens") or 8192)
    parts = _page_images(pages, group, cfg, budget)
    parts.append(text_part("DOCUMENT\n" + layout.prompt_text(document, group)))
    scope = (f"Extract the line items on page(s) {', '.join(map(str, group))} only "
             f"(part {i} of {total} of the document)." if total > 1 else "Extract all line items.")
    try:
        return _call(cfg, parts, ITEMS_PROMPT, ITEMS_SCHEMA, "invoice_line_items", scope, max_tokens)
    except ExtractionError as e:
        raise ExtractionError(f"Line items, pages {group[0]}-{group[-1]}: {e}", raw=e.raw)


def merge_items(chunks: list[Result]) -> list[dict]:
    """Chunk results in page order; drops a row repeated at a chunk boundary."""
    items: list[dict] = []
    for r in chunks:
        got = [it for it in (r.data.get("line_items") or []) if isinstance(it, dict)]
        if items and got and _item_key(items[-1]) == _item_key(got[0]):
            got = got[1:]
        items.extend(got)
    return items


def extract(pages: list[Page], document: dict, cfg: dict) -> tuple[dict, list[dict], list[Result]]:
    """Both model passes. LangGraph runs them in parallel; EXTRACT_ORCHESTRATOR=sequential (or no
    langgraph installed) runs them one after the other."""
    if (cfg.get("orchestrator") or "langgraph") == "langgraph":
        try:
            from . import graph
        except ImportError:
            log.warning("langgraph not installed: sequential extraction")
        else:
            return graph.extract(pages, document, cfg)
    header = header_pass(pages, document, cfg)
    groups = _chunks(document)
    chunks = [items_pass(pages, document, cfg, g, i, len(groups)) for i, g in enumerate(groups, 1)]
    return header.data, merge_items(chunks), [header] + chunks


def _item_key(it: dict) -> tuple:
    return tuple(clean_text(it.get(k)) for k in ("description", "quantity", "amount"))


# ---------------------------------------------------------------- assembly: normalized data + evidence

def _evidence(document: dict, index: dict, refs, original) -> list[dict]:
    out = []
    for ref in refs or []:
        ev = layout.resolve_source(document, str(ref), index)
        if not ev:
            continue
        if original and ev.get("page") and isinstance(original, str):
            exact = layout.word_boxes(document, ev["page"], original)
            if exact:
                ev["bbox"] = exact
        out.append(ev)
    return out


def assemble(header: dict, items: list[dict], document: dict) -> tuple[dict, dict]:
    index = layout.blocks_by_id(document)
    lang = language_code(header.get("language"))
    sources: dict[str, dict] = {}

    def field(path: str, f, kind: str):
        f = f if isinstance(f, dict) else {"value": f, "source": []}
        original = clean_text(f.get("value"))
        if kind == "number":
            value = to_number(original, lang)
        elif kind == "rate":
            value = to_rate(original, lang)
        elif kind == "currency":
            value = currency_code(original) or currency_in_text(original)
        elif kind == "date":
            value = parse_date(original, lang, month_first=False)
        else:
            value = original
        sources[path] = {"original_value": original, "normalized_value": value,
                         "evidence": _evidence(document, index, f.get("source"), original),
                         "cited": [str(r) for r in f.get("source") or []]}
        return value

    data: dict = {"document_type": header.get("document_type") or "invoice", "language": lang}
    data["currency"] = field("currency", header.get("currency"), "currency")
    if not data["currency"]:  # infer from printed amounts ("1 250,50 €")
        for k in ("total", "subtotal", "amount_due"):
            cur = currency_in_text((header.get(k) or {}).get("value"))
            if cur:
                data["currency"] = cur
                sources["currency"].update(normalized_value=cur, inferred_from=k)
                break
    month_first = (lang or "").startswith("en") and data["currency"] == "USD"
    for k in TEXT_FIELDS:
        data[k] = field(k, header.get(k), "text")
    for k in DATE_FIELDS:
        data[k] = field(k, header.get(k), "date")
        if month_first and sources[k]["original_value"]:
            data[k] = sources[k]["normalized_value"] = parse_date(sources[k]["original_value"], lang, True)
    for party in ("vendor", "customer"):
        p = header.get(party) if isinstance(header.get(party), dict) else {}
        data[party] = {k: field(f"{party}.{k}", p.get(k), "text") for k in PARTY_KEYS}
    for k in MONEY_FIELDS:
        data[k] = field(k, header.get(k), "number")
    data["taxes"] = []
    for i, t in enumerate(x for x in (header.get("taxes") or []) if isinstance(x, dict)):
        data["taxes"].append({
            "label": field(f"taxes[{i}].label", t.get("label"), "text"),
            "rate": field(f"taxes[{i}].rate", t.get("rate"), "rate"),
            "base": field(f"taxes[{i}].base", t.get("base"), "number"),
            "amount": field(f"taxes[{i}].amount", t.get("amount"), "number"),
        })

    data["line_items"] = []
    for it in items:
        originals = {k: clean_text(it.get(k)) for k in ITEM_KEYS}
        if not any(originals.values()):
            continue
        norm = {k: (to_rate(v, lang) if k == "tax_rate" else to_number(v, lang) if k in ITEM_NUMBERS else v)
                for k, v in originals.items()}
        i = len(data["line_items"])
        data["line_items"].append(norm)
        sources[f"line_items[{i}]"] = {
            "original_value": originals, "normalized_value": norm,
            "evidence": _evidence(document, index, it.get("source"), None),
            "cited": [str(r) for r in it.get("source") or []],
            "discount_percent": bool(originals.get("discount") and "%" in originals["discount"]),
        }
    return normalize(data), sources


# ---------------------------------------------------------------- job

def _summaries(pages: list[Page], document: dict) -> list[dict]:
    src = {pg["page"]: pg for pg in document.get("pages", [])}
    return [{**p.summary(), "source": (src.get(p.number) or {}).get("source"),
             **({"ocr_reused": True} if (src.get(p.number) or {}).get("reused") else {})} for p in pages]


def run(file_bytes: bytes, mime: str, cfg: dict, invoice: dict, on_stage=lambda s: None,
        previous_document: dict | None = None, on_document=lambda d: None) -> dict:
    """Stages 2-5 for one file. Returns everything save_result needs.

    Retries: the OCR result (stage 3, the slow part for scans) is handed to `on_document` as soon as it
    exists, so it survives a later failure; a re-run on the same file passes it back as
    `previous_document` and only redoes pages whose OCR failed. Both model passes always run again
    together: half-finished extractions are never kept."""
    t = time.perf_counter()

    on_stage("preprocessing")
    try:
        pages = load_pages(file_bytes, mime, cfg)
    except Exception as e:
        raise ExtractionError(f"Could not read file: {e}")
    metrics.stage_done("preprocessing", t)

    t = time.perf_counter()
    on_stage("ocr")
    sha = invoice.get("sha256") or ingest.sha256(file_bytes)
    if previous_document and previous_document.get("sha256") != sha:
        previous_document = None   # a different file: nothing to reuse
    document, ocr_warnings = layout.build(pages, cfg, previous_document)
    document["sha256"] = sha
    on_document(document)
    metrics.stage_done("ocr", t)

    t = time.perf_counter()
    on_stage("extracting")
    try:
        header, items, calls = extract(pages, document, cfg)
    except OSError as e:  # PIL could not decode an image
        raise ExtractionError(f"Could not read image: {e}")
    data, sources = assemble(header, items, document)
    repair_issues = repair.apply(data, sources, document, data.get("language"))
    metrics.stage_done("extracting", t)

    t = time.perf_counter()
    on_stage("verifying")
    validation = verification.verify(
        data, sources, document, invoice_id=invoice["id"], cfg=cfg,
        extra_issues=ocr_warnings + _ingest_warnings(invoice) + verification.quality_issues(document)
        + repair_issues)
    metrics.stage_done("verifying", t)

    tokens = lambda attr: (sum(getattr(r, attr) or 0 for r in calls)  # noqa: E731
                           if any(getattr(r, attr) is not None for r in calls) else None)
    raw = "\n\n".join(f"--- {name} ---\n{r.raw}" for name, r in
                      zip(["header"] + [f"line items {i}" for i in range(1, len(calls))], calls))
    return {"data": data, "sources": sources, "validation": validation, "document": document,
            "pages": _summaries(pages, document), "model": calls[0].model, "raw": raw,
            "input_tokens": tokens("input_tokens"), "output_tokens": tokens("output_tokens")}


def _ingest_warnings(invoice: dict) -> list[dict]:
    meta = invoice.get("doc_meta") or {}
    if meta.get("repaired"):
        return [{"code": "pdf_repaired", "severity": "warning",
                 "message": "The PDF was damaged and repaired on open; some content may be missing."}]
    return []


def process_invoice(invoice_id: int, job_id: str | None = None, claimed: bool = False) -> dict | None:
    """claimed=True: the queue already marked the row as processing (db.take_next_job)."""
    if not claimed and not db.claim(invoice_id, job_id):
        log.info("invoice %s: stale or deleted job %s, skipped", invoice_id, job_id)
        return None
    inv = db.get_invoice(invoice_id)
    cfg = config.load()
    provider = cfg["provider"]
    model = cfg["anthropic_model"] if provider == "anthropic" else cfg["openai_model"]
    t0 = time.perf_counter()
    elapsed = lambda: int((time.perf_counter() - t0) * 1000)  # noqa: E731

    def on_stage(stage: str):
        if job_id and db.job_id(invoice_id) != job_id:  # re-queued or deleted meanwhile
            raise Stopped()
        db.set_stage(invoice_id, stage)

    try:
        if not storage.exists(inv["image_path"]):
            raise ExtractionError("File is missing")
        data = storage.read(inv["image_path"])
        if inv.get("sha256") and ingest.sha256(data) != inv["sha256"]:
            raise ExtractionError("Stored file does not match its SHA-256 (corrupted on disk)")
        out = run(data, inv["mime_type"], cfg, inv, on_stage, previous_document=inv.get("document"),
                  on_document=lambda d: db.save_document(invoice_id, d))
        if job_id and db.job_id(invoice_id) != job_id:
            raise Stopped()
        status = webhooks.apply_policy(out["validation"]["status"], inv.get("review_policy"))
        db.save_result(invoice_id, status=status, data=out["data"], sources=out["sources"],
                       validation=out["validation"], document=out["document"], pages=out["pages"],
                       provider=provider, model=out["model"], duration_ms=elapsed(), raw_output=out["raw"],
                       input_tokens=out["input_tokens"], output_tokens=out["output_tokens"])
        metrics.job_done(status, t0)
        if status == "validated":
            webhooks.invoice_validated(invoice_id)
    except Stopped:
        log.info("invoice %s: superseded while running", invoice_id)
        return None
    except ExtractionError as e:
        db.save_error(invoice_id, error=str(e), provider=provider, model=model, duration_ms=elapsed(),
                      raw_output=e.raw)
        metrics.job_done("error", t0)
    except Exception as e:  # never leave a row stuck in "processing"
        log.exception("invoice %s failed", invoice_id)
        db.save_error(invoice_id, error=f"Internal error: {e}", provider=provider, model=model,
                      duration_ms=elapsed(), raw_output=None)
        metrics.job_done("error", t0)
    return db.get_invoice(invoice_id)
