"""Stage 3, document understanding: one layout-aware representation for every page.

    {"pages": [{"page": 1, "kind": "digital", "source": "native" | "paddleocr" | "vl" | "image" | "ocr_failed",
                "width": 595.0, "height": 842.0, "orientation": 0,
                "blocks": [{"id": "p1-b3", "type": "text", "order": 3, "bbox": [x0, y0, x1, y1], "text": "..."},
                           {"id": "p1-t1", "type": "table", "order": 5, "bbox": [...],
                            "rows": [["Désignation", "Qté", ...], ...], "row_bboxes": [[...], ...]}],
                "words": [[x0, y0, x1, y1, "word", "p1-b3"], ...]}]}

Coordinates are fractions of the page (0..1, origin top-left), so the review UI can draw them on
any render size. Digital pages are read natively with PyMuPDF (exact text, no OCR). Scanned pages
and photos go to the OCR backend:
    service  ocr_service/ (PaddleOCR-VL pipeline: layout detection, reading order, tables, boxes)
    vl       PaddleOCR-VL on a llama-server directly ("OCR:" prompt): text only, no boxes
    none     no OCR; the extraction model reads the page image alone
OCR failures don't fail the job: the page falls back to image-only and a warning is recorded.
"""
import base64
import logging
import re

import httpx
import pymupdf

from . import rtl

log = logging.getLogger("invoice.layout")


def _norm_box(rect, w: float, h: float) -> list[float]:
    x0, y0, x1, y1 = rect
    return [round(max(0.0, min(1.0, v)), 4) for v in (x0 / w, y0 / h, x1 / w, y1 / h)]


def _inside(box: list[float], area: list[float]) -> bool:
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return area[0] <= cx <= area[2] and area[1] <= cy <= area[3]


def _clean(s) -> str:
    return re.sub(r"[ \t]+", " ", str(s or "")).strip()


# ---------------------------------------------------------------- native (digital PDF pages)

_HEAD_DIGITS = re.compile(r"-?\d{1,3}")
_TAIL_DIGITS = re.compile(r"\d{3}(?:[ .\u202f\u00a0]\d{3})*(?:[.,]\d{1,2})?(?!\d)")


def _restore_clipped_words(t, raw: list[list], words: list) -> list[list]:
    """Table detection can put a cell edge a few points inside the text ("ociété" for "Société" when the
    box starts at x=56 and the text at x=51): a word crossing the cell's left or right edge is put back
    whole, from the page's own word list."""
    rows = getattr(t, "rows", None) or []
    if len(rows) != len(raw):
        return raw
    out = []
    for row, trow in zip(raw, rows):
        row = list(row)
        cells = list(getattr(trow, "cells", None) or [])
        for c, cell in enumerate(cells[:len(row)]):
            if not cell or not row[c]:
                continue
            r = pymupdf.Rect(cell)
            lines = row[c].split("\n")
            for w in words:
                wr = pymupdf.Rect(w[:4])
                if not wr.intersects(r) or not (wr.x0 < r.x0 - 0.5 or wr.x1 > r.x1 + 0.5):
                    continue
                full = w[4]
                for i, line in enumerate(lines):
                    toks = line.split(" ")
                    if wr.x0 < r.x0 - 0.5 and toks and toks[0] and toks[0] != full and full.endswith(toks[0]):
                        toks[0] = full
                    elif wr.x1 > r.x1 + 0.5 and toks and toks[-1] and toks[-1] != full and full.startswith(toks[-1]):
                        toks[-1] = full
                    else:
                        continue
                    lines[i] = " ".join(toks)
                    break
            row[c] = "\n".join(lines)
        out.append(row)
    return out


def _join_split_numbers(t, raw: list[list], words: list) -> list[list]:
    """Table detection can cut "6 500,00 DH" into two cells ("6" | "500,00 DH") at the thousands space.
    Rejoin them when the two words sit on one line with an ordinary word gap between them (a real
    column gap is several times wider)."""
    rows = getattr(t, "rows", None) or []
    if len(rows) != len(raw):
        return raw
    out = []
    for row, trow in zip(raw, rows):
        row = list(row)
        cells = list(getattr(trow, "cells", None) or [])
        if len(cells) != len(row):
            out.append(row)
            continue
        for a in range(len(row) - 1):
            head = (row[a] or "").strip()
            if not cells[a] or not _HEAD_DIGITS.fullmatch(head):
                continue
            b = next((k for k in range(a + 1, len(row)) if (row[k] or "").strip()), None)
            if b is None or not cells[b]:
                continue
            tail = (row[b] or "").strip()
            first = tail.split()[0] if tail.split() else ""
            if not _TAIL_DIGITS.match(first):
                continue
            ra, rb = pymupdf.Rect(cells[a]), pymupdf.Rect(cells[b])
            wa = [w for w in words if w[4] == head and pymupdf.Rect(w[:4]).intersects(ra)]
            wb = [w for w in words if w[4] == first and pymupdf.Rect(w[:4]).intersects(rb)]
            if any(abs(x[1] - y[1]) < 1 and 0 <= y[0] - x[2] < 0.6 * (x[3] - x[1]) for x in wa for y in wb):
                row[b] = f"{head} {tail}"
                row[a] = ""
        out.append(row)
    return out


def _upright_unrotated(page: pymupdf.Page) -> bool:
    """Most text lines run left to right in the page's unrotated coordinate system."""
    upright = other = 0
    for b in page.get_text("dict").get("blocks", []):
        for line in b.get("lines", []):
            n = sum(len(s.get("text", "")) for s in line.get("spans", []))
            if tuple(round(x) for x in line.get("dir", (1, 0))) == (1, 0):
                upright += n
            else:
                other += n
    return upright > other


def native_layout(page: pymupdf.Page, number: int) -> dict:
    w, h = page.rect.width, page.rect.height
    rot = page.rotation_matrix  # text coordinates are unrotated; bring them into the displayed page

    def box(r) -> list[float]:
        return _norm_box(tuple(pymupdf.Rect(r) * rot), w, h)

    tables = []
    try:
        found = page.find_tables().tables
    except Exception as e:  # table detection is best effort
        log.warning("page %d: table detection failed: %s", number, e)
        found = []
    page_words = page.get_text("words") if found else []
    for i, t in enumerate(found, 1):
        raw = _join_split_numbers(t, _restore_clipped_words(t, t.extract(), page_words), page_words)
        rbs = [r.bbox for r in t.rows] if len(t.rows) == len(raw) else [None] * len(raw)
        pairs = [([_clean(c) for c in row], rb) for row, rb in zip(raw, rbs)]
        pairs = [(r, rb) for r, rb in pairs if any(r)]  # drop empty rows, keeping boxes aligned
        if len(pairs) < 2:
            continue
        tables.append({"id": f"p{number}-t{i}", "type": "table", "bbox": box(t.bbox), "_raw": tuple(t.bbox),
                       "rows": [r for r, _ in pairs],
                       "row_bboxes": [box(rb) if rb else None for _, rb in pairs]})

    blocks = []
    for b in page.get_text("blocks"):
        x0, y0, x1, y1, text, bno, btype = b[:7]
        text = _clean(text.replace("\n", " ")) if btype == 0 else ""
        if not text:
            continue
        bb = box((x0, y0, x1, y1))
        if any(_inside(bb, t["bbox"]) for t in tables):
            continue  # already represented as table cells
        blocks.append({"bno": bno, "type": "text", "bbox": bb, "text": text, "_raw": (x0, y0, x1, y1)})

    # Reading order: top to bottom where the text is upright. A page with /Rotate whose text runs
    # left to right in its own coordinates (rotated for display only) is read in those coordinates,
    # otherwise its rows come out bottom-up.
    if page.rotation and _upright_unrotated(page):
        key = lambda b: (round(b["_raw"][1] / h, 3), b["_raw"][0])   # noqa: E731
    else:
        key = lambda b: (round(b["bbox"][1], 2), b["bbox"][0])        # noqa: E731
    ordered = sorted(blocks + tables, key=key)
    for b in ordered:
        b.pop("_raw", None)
    bno_to_id, n = {}, 0
    for order, b in enumerate(ordered, 1):
        b["order"] = order
        if b["type"] == "text":
            n += 1
            b["id"] = f"p{number}-b{n}"
            bno_to_id[b.pop("bno")] = b["id"]

    words = []
    for x0, y0, x1, y1, word, bno, *_ in page.get_text("words"):
        wb = box((x0, y0, x1, y1))
        owner = bno_to_id.get(bno) or next((t["id"] for t in tables if _inside(wb, t["bbox"])), None)
        words.append([*wb, word, owner])

    # Arabic written in visual order by the PDF generator -> logical order (app/rtl.py). Text blocks and
    # table cells are judged as separate groups: PyMuPDF can return one in logical, the other in visual order.
    texts = [b for b in ordered if b["type"] == "text"]
    for b, t in zip(texts, rtl.fix_all([b["text"] for b in texts])):
        b["text"] = t
    for t in (b for b in ordered if b["type"] == "table"):
        flat = rtl.fix_all([c for row in t["rows"] for c in row])
        it = iter(flat)
        t["rows"] = [[next(it) for _ in row] for row in t["rows"]]
    for wd, t in zip(words, rtl.fix_all([wd[4] for wd in words])):
        wd[4] = t

    return {"page": number, "source": "native", "width": round(w, 1), "height": round(h, 1),
            "blocks": ordered, "words": words}


# ---------------------------------------------------------------- OCR backends

def _reading_order(blocks: list[dict]) -> list[dict]:
    """PaddleOCR's reading order, with unnumbered blocks (tables) slotted in by vertical position."""
    ordered = sorted((b for b in blocks if b.get("order") is not None), key=lambda b: b["order"])
    out = list(ordered)
    for b in (b for b in blocks if b.get("order") is None):
        top = (b.get("bbox") or [0, 0])[1]
        idx = next((i for i, o in enumerate(out) if (o.get("bbox") or [0, 0])[1] > top), len(out))
        out.insert(idx, b)
    return out


def _ocr_service(image: bytes, number: int, cfg: dict) -> dict:
    url = (cfg.get("ocr_service_url") or "").rstrip("/")
    if not url:
        raise RuntimeError("OCR service URL is not set")
    r = httpx.post(f"{url}/parse", files={"file": ("page.png", image, "image/png")},
                   timeout=float(cfg.get("request_timeout") or 300))
    if r.status_code >= 400:
        raise RuntimeError(f"OCR service returned {r.status_code}: {r.text[:300]}")
    j = r.json()
    w, h = float(j["width"]), float(j["height"])
    blocks, nb, nt = [], 0, 0
    for b in _reading_order(j.get("blocks", [])):
        bb = _norm_box(b["bbox"], w, h) if b.get("bbox") else None
        if b.get("rows"):
            nt += 1
            blocks.append({"id": f"p{number}-t{nt}", "type": "table", "bbox": bb, "rows": b["rows"],
                           "row_bboxes": None, "label": b.get("label")})
        elif _clean(b.get("text")):
            nb += 1
            blocks.append({"id": f"p{number}-b{nb}", "type": "text", "bbox": bb,
                           "text": _clean(b["text"].replace("\n", " ")), "label": b.get("label")})
    for i, b in enumerate(blocks, 1):
        b["order"] = i
    return {"source": "paddleocr", "blocks": blocks, "words": [], "orientation": int(j.get("angle") or 0),
            "ocr_model": j.get("model")}


def _ocr_vl(image: bytes, number: int, cfg: dict) -> dict:
    base = (cfg.get("ocr_vl_base_url") or "").rstrip("/")
    if not base:
        raise RuntimeError("PaddleOCR-VL base URL is not set")
    body = {"model": cfg.get("ocr_vl_model") or "PaddleOCR-VL", "temperature": 0, "max_tokens": 4096,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(image).decode()}},
                {"type": "text", "text": "OCR:"}]}]}
    r = httpx.post(f"{base}/chat/completions", json=body, timeout=float(cfg.get("request_timeout") or 300))
    if r.status_code >= 400:
        raise RuntimeError(f"PaddleOCR-VL returned {r.status_code}: {r.text[:300]}")
    text = r.json()["choices"][0]["message"].get("content") or ""
    lines = [_clean(x) for x in text.splitlines() if _clean(x)]
    blocks = [{"id": f"p{number}-l{i}", "type": "text", "order": i, "bbox": None, "text": t}
              for i, t in enumerate(lines, 1)]
    return {"source": "vl", "blocks": blocks, "words": []}


_BACKENDS = {"service": _ocr_service, "vl": _ocr_vl}


def unskew_box(box: list[float] | None, angle: float, orig: list, rotated: list) -> list[float] | None:
    """Box (fractions) on a page deskewed by `angle` (PIL rotate, expand=True) -> box on the original page."""
    if not box:
        return box
    import math
    (w0, h0), (w1, h1) = orig, rotated
    t = math.radians(angle)
    c, s = math.cos(t), math.sin(t)
    pts = []
    for fx, fy in ((box[0], box[1]), (box[2], box[1]), (box[0], box[3]), (box[2], box[3])):
        x, y = fx * w1 - w1 / 2, fy * h1 - h1 / 2
        pts.append((x * c - y * s + w0 / 2, x * s + y * c + h0 / 2))
    return _norm_box((min(p[0] for p in pts), min(p[1] for p in pts),
                      max(p[0] for p in pts), max(p[1] for p in pts)), w0, h0)


def _unskew(res: dict, info: dict) -> dict:
    angle, sizes = info.get("deskew"), info.get("deskew_sizes")
    if not angle or not sizes:
        return res
    for b in res.get("blocks", []):
        b["bbox"] = unskew_box(b.get("bbox"), angle, *sizes)
        if b.get("row_bboxes"):
            b["row_bboxes"] = [unskew_box(rb, angle, *sizes) for rb in b["row_bboxes"]]
    res["words"] = [[*unskew_box(w[:4], angle, *sizes), *w[4:]] for w in res.get("words", [])]
    res["deskew"] = angle
    return res


_OCR_SOURCE = {"service": "paddleocr", "vl": "vl"}


def build(pages: list, cfg: dict, previous: dict | None = None) -> tuple[dict, list[dict]]:
    """Representation for all pages + warnings (OCR failures). `pages` are documents.Page objects.

    `previous` is the representation saved by an earlier run on the *same file* (the caller checks the
    SHA-256). Its pages OCR'd successfully with the current backend are reused; pages whose OCR failed
    (or that were read as images only) are OCR'd again. Digital pages are always re-read natively (fast)."""
    backend = cfg.get("ocr_backend") or "none"
    out, warnings = [], []
    reusable = {}
    if previous and previous.get("ocr_backend") == backend and backend in _OCR_SOURCE:
        reusable = {pg["page"]: pg for pg in previous.get("pages", [])
                    if pg.get("source") == _OCR_SOURCE[backend] and pg.get("blocks")}
    for p in pages:
        base = {"page": p.number, "kind": p.kind, "width": round(p.width, 1), "height": round(p.height, 1),
                "orientation": p.orientation, "quality": p.quality or None}
        if p.layout is not None:
            out.append({**base, **p.layout, "kind": p.kind})
            continue
        fn = _BACKENDS.get(backend)
        if fn is None or p.image is None:
            out.append({**base, "source": "image", "blocks": [], "words": []})
            continue
        prev = reusable.get(p.number)
        if prev:   # OCR'd successfully by an earlier run on the same file: don't redo the slow part
            out.append({**base, **{k: prev[k] for k in ("source", "blocks", "words", "orientation", "ocr_model") if k in prev},
                        "reused": True})
            continue
        try:
            res = _unskew(fn(p.image, p.number, cfg), p.info)
            out.append({**base, **res, "orientation": res.get("orientation", p.orientation)})
        except Exception as e:
            log.warning("page %d: OCR failed: %s", p.number, e)
            warnings.append({"code": "ocr_failed", "severity": "warning", "page": p.number,
                             "message": f"Page {p.number}: OCR failed ({e}); the model read the image only."})
            out.append({**base, "source": "ocr_failed", "blocks": [], "words": []})
    return {"pages": out, "ocr_backend": backend}, warnings


# ---------------------------------------------------------------- helpers for stages 4 and 5

def table_markdown(rows: list[list[str]], numbered: bool = True) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    lines = []
    for i, r in enumerate(rows):
        prefix = f"r{i} " if numbered else ""
        lines.append(prefix + "| " + " | ".join(c.replace("|", "/") for c in r) + " |")
    return "\n".join(lines)


def prompt_text(document: dict, page_numbers: list[int] | None = None) -> str:
    """Compact, id-tagged text the extraction model cites as evidence. Table rows are r0 (header), r1...
    A table that continues on a later page without its header row is annotated with the columns of the
    last header seen (also on pages outside `page_numbers`), so its cells don't shift columns."""
    out = []
    header = None   # (table id, header row) of the last table that had one
    for pg in document.get("pages", []):
        if page_numbers and pg["page"] not in page_numbers:
            for b in pg.get("blocks", []):
                if b["type"] == "table" and b.get("rows") and is_header_row(b["rows"][0]):
                    header = (b["id"], b["rows"][0])
            continue
        head = f"=== Page {pg['page']} ({pg.get('kind')}, {pg.get('source')}) ==="
        if not pg.get("blocks"):
            out.append(f"{head}\n(no text available: read the page image; cite it as \"p{pg['page']}-image\")")
            continue
        lines = [head]
        for b in pg["blocks"]:
            if b["type"] == "table":
                rows, note = b.get("rows") or [], ""
                if rows and is_header_row(rows[0]):
                    header = (b["id"], rows[0])
                elif rows and header and len(rows[0]) <= len(header[1]):
                    note = (f" (continues {header[0]} without a header: r0 is a data row; "
                            f"columns: | {' | '.join(header[1])} |)")
                lines.append(f"[{b['id']}] TABLE{note}\n{table_markdown(rows)}")
            else:
                lines.append(f"[{b['id']}] {b['text']}")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def is_header_row(row: list[str]) -> bool:
    """Column titles ("Désignation | Qté | PU HT") rather than a data row: mostly cells without digits."""
    cells = [c for c in row if (c or "").strip()]
    if len(cells) < 2:
        return False
    digits = sum(bool(re.search(r"\d", c)) for c in cells)
    return digits <= len(cells) // 4 and any(re.search(r"[^\W\d_]", c) for c in cells)


def blocks_by_id(document: dict) -> dict:
    return {b["id"]: {**b, "page": pg["page"]} for pg in document.get("pages", []) for b in pg.get("blocks", [])}


def resolve_source(document: dict, ref: str, index: dict | None = None) -> dict | None:
    """'p1-b3' / 'p1-t1:r2' / 'p2-image' -> {"page", "block", "row", "bbox", "text"}."""
    index = index if index is not None else blocks_by_id(document)
    ref = (ref or "").strip().strip("[]")
    m = re.fullmatch(r"(p(\d+)-[a-z]\d+)(?:[:\s]*r(\d+))?", ref)
    if m and m.group(1) in index:
        b = index[m.group(1)]
        if b["type"] == "table":
            if m.group(3) is not None:
                row = int(m.group(3))
                rows = b.get("rows") or []
                if row < len(rows):
                    rb = (b.get("row_bboxes") or [None] * len(rows))
                    return {"page": b["page"], "block": b["id"], "row": row,
                            "bbox": (rb[row] if row < len(rb) else None) or b.get("bbox"),
                            "text": " | ".join(rows[row])}
            return {"page": b["page"], "block": b["id"], "bbox": b.get("bbox"),
                    "text": "\n".join(" | ".join(r) for r in b.get("rows") or [])}
        return {"page": b["page"], "block": b["id"], "bbox": b.get("bbox"), "text": b.get("text", "")}
    m = re.fullmatch(r"p(\d+)-image", ref)
    if m:
        return {"page": int(m.group(1)), "block": None, "bbox": None, "text": None}
    return None


def full_text(document: dict) -> str:
    parts = []
    for pg in document.get("pages", []):
        for b in pg.get("blocks", []):
            parts.append(b.get("text") or "\n".join(" | ".join(r) for r in b.get("rows") or []))
    return "\n".join(parts)


def has_full_text(document: dict) -> bool:
    """True when every page has text (native or OCR), so "not found in the document" is meaningful."""
    pages = document.get("pages", [])
    return bool(pages) and all(pg.get("blocks") for pg in pages)


def word_boxes(document: dict, page: int, needle: str) -> list[float] | None:
    """Tight box around consecutive words matching `needle` on a page (digital pages only)."""
    tokens = needle.split()
    if not tokens:
        return None
    for pg in document.get("pages", []):
        if pg["page"] != page:
            continue
        words = pg.get("words") or []
        texts = [w[4] for w in words]
        for i in range(len(texts) - len(tokens) + 1):
            if all(_tok_eq(texts[i + k], tokens[k]) for k in range(len(tokens))):
                ws = words[i:i + len(tokens)]
                return [min(w[0] for w in ws), min(w[1] for w in ws), max(w[2] for w in ws), max(w[3] for w in ws)]
    return None


def _tok_eq(a: str, b: str) -> bool:
    strip = lambda s: re.sub(r"[^\w]", "", s.lower())  # noqa: E731
    return strip(a) == strip(b) and strip(a) != ""
