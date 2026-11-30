"""Live stage-3 test against a running OCR service (skipped unless OCR_SERVICE_URL is set):

    OCR_SERVICE_URL=http://127.0.0.1:8091 pytest tests/test_ocr_live.py
"""
import os

import pytest

from app import layout
from app.documents import load_pages
from fixtures import scanned_pdf

URL = os.getenv("OCR_SERVICE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="OCR_SERVICE_URL not set")


def test_scanned_page_layout_from_paddleocr():
    pages = load_pages(scanned_pdf(), "application/pdf", {})
    doc, warnings = layout.build(pages, {"ocr_backend": "service", "ocr_service_url": URL, "request_timeout": "900"})
    assert not warnings
    pg = doc["pages"][0]
    assert pg["source"] == "paddleocr"
    types = [b["type"] for b in pg["blocks"]]
    assert "table" in types
    table = next(b for b in pg["blocks"] if b["type"] == "table")
    assert any("A-100" in c for r in table["rows"] for c in r)
    # the table sits between the header blocks and the totals in reading order
    texts = [b.get("text", "") for b in pg["blocks"]]
    t = types.index("table")
    assert any("Client" in x for x in texts[:t]) and any("Total TTC" in x for x in texts[t:])
    assert all(0 <= v <= 1 for b in pg["blocks"] for v in (b["bbox"] or []))
    text = layout.prompt_text(doc)
    assert "F-2026-0042" in text and "1 159,13" in text


def test_scanned_invoice_validated_end_to_end(monkeypatch, clean_db):
    """Scan -> PaddleOCR blocks -> (fake) model citing OCR block ids -> evidence matched -> validated."""
    from app import config, db, extraction, providers
    from fixtures import fake_model

    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model())
    monkeypatch.setattr(config, "load", lambda: {**config_defaults(), "ocr_backend": "service",
                                                 "ocr_service_url": URL, "request_timeout": "900"})
    from app import ingest
    from app.storage import storage
    data = scanned_pdf()
    info = ingest.inspect(data)
    storage.put("live-scan.pdf", data)
    iid = db.insert_invoice("scan.pdf", "live-scan.pdf", info.mime, sha256=info.sha256, page_count=1, meta=info.meta)
    inv = extraction.process_invoice(iid, db.job_id(iid))
    assert inv["status"] == "validated", inv["validation"]["issues"]
    assert inv["validation"]["evidence"]["total"] == "matched"
    assert inv["sources"]["total"]["evidence"][0]["bbox"] is not None
    assert [i["reference"] for i in inv["data"]["line_items"]] == ["A-100", "B-200"]


def config_defaults():
    from app import config
    return {k: os.getenv(env, default) for k, (env, default) in config.FIELDS.items()}
