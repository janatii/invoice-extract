"""Stage 3 OCR service: PaddleOCR-VL 1.6 pipeline behind one HTTP endpoint.

Layout detection, reading order and orientation run here (CPU, PaddlePaddle). The cropped regions
are recognized by PaddleOCR-VL served by llama.cpp (any GPU llama.cpp supports, AMD included):

    start-paddleocr-vl.ps1        # llama-server with the GGUF on :8082
    start-ocr-service.ps1         # this service on :8091

POST /parse (multipart field "file": PNG/JPEG of one page) ->
    {"width": px, "height": px, "angle": 0, "model": "PaddleOCR-VL-1.6",
     "blocks": [{"label": "text", "order": 1, "bbox": [x0, y0, x1, y1], "text": "..."},
                {"label": "table", "order": 4, "bbox": [...], "text": "<html>", "rows": [["a", "b"], ...]}]}
"""
import html.parser
import io
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from PIL import Image

VL_URL = os.getenv("PADDLEOCR_VL_URL", "http://127.0.0.1:8082/v1")
VL_MODEL = os.getenv("PADDLEOCR_VL_MODEL", "PaddleOCR-VL-1.6")
MAX_CONCURRENCY = int(os.getenv("PADDLEOCR_VL_CONCURRENCY", "2"))
# UVDoc unwarping for curved/perspective-distorted photos (slower on CPU; off for flat scans).
UNWARP = os.getenv("PADDLEOCR_UNWARP", "false").lower() in ("1", "true", "yes")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ocr-service")
app = FastAPI(title="Invoice OCR service")
_pipeline = None
_lock = threading.Lock()  # one page at a time: the layout model and the GPU are shared


def pipeline():
    global _pipeline
    if _pipeline is None:
        from paddleocr import PaddleOCRVL
        log.info("loading PaddleOCR-VL pipeline (recognition at %s)", VL_URL)
        _pipeline = PaddleOCRVL(pipeline_version="v1.6", vl_rec_backend="llama-cpp-server",
                                vl_rec_server_url=VL_URL, vl_rec_api_model_name=VL_MODEL,
                                vl_rec_max_concurrency=MAX_CONCURRENCY,
                                use_doc_orientation_classify=True, use_doc_unwarping=UNWARP)
    return _pipeline


class _TableParser(html.parser.HTMLParser):
    """<table><tr><td>..</td></tr></table> -> rows of cell text (colspan repeated)."""

    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell, self._span = [], None, None, 1

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell, self._span = [], int(dict(attrs).get("colspan") or 1)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            text = re.sub(r"\s+", " ", "".join(self._cell)).strip()
            self._row.extend([text] * max(1, self._span))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def table_rows(content: str) -> list[list[str]] | None:
    if "<t" in content:
        p = _TableParser()
        p.feed(content)
        return p.rows or None
    lines = [ln for ln in content.splitlines() if ln.strip().startswith("|")]  # markdown table
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines
            if not re.fullmatch(r"[\s|:\-]+", ln)]
    return rows or None


@app.get("/health")
def health():
    return {"ok": True, "vl_url": VL_URL, "loaded": _pipeline is not None}


@app.post("/parse")
def parse(file: UploadFile = File(...)):
    data = file.file.read()
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            w, h = img.size
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "page.png"
                img.save(path)
                t = time.perf_counter()
                with _lock:
                    results = list(pipeline().predict(str(path)))
                log.info("parsed %dx%d page in %.1fs", w, h, time.perf_counter() - t)
    except Exception as e:
        log.exception("parse failed")
        raise HTTPException(500, f"OCR failed: {e}")
    res = results[0].json.get("res", results[0].json) if results else {}
    blocks = []
    for b in res.get("parsing_res_list") or []:
        label, content = b.get("block_label") or "text", b.get("block_content") or ""
        if label in ("image", "seal", "chart") and not content.strip():
            continue
        out = {"label": label, "order": b.get("block_order"), "bbox": [float(x) for x in b.get("block_bbox") or []][:4],
               "text": content}
        if label == "table":
            out["rows"] = table_rows(content)
        blocks.append(out)
    angle = (res.get("doc_preprocessor_res") or {}).get("angle") or 0
    return {"width": w, "height": h, "angle": int(angle) if angle and angle > 0 else 0, "model": VL_MODEL,
            "blocks": blocks}
