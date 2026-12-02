"""Re-extracting after a failure: the OCR result is kept and reused, both model passes run again."""
import pymupdf
import pytest
from fastapi.testclient import TestClient

from app import config, extraction, jobqueue, layout, main, providers
from fixtures import fake_model, invoice_pdf, scanned_pdf


@pytest.fixture
def ocr(monkeypatch):
    """Fake PaddleOCR service: returns the invoice's text blocks; counts calls; can be switched off."""
    state = {"calls": 0, "down": False}
    page = pymupdf.open(stream=invoice_pdf(), filetype="pdf")[0]
    blocks = layout.native_layout(page, 1)["blocks"]

    def service(image, number, cfg):
        state["calls"] += 1
        if state["down"]:
            raise RuntimeError("OCR service unreachable")
        return {"source": "paddleocr", "blocks": blocks, "words": [], "ocr_model": "fake-paddle"}

    monkeypatch.setitem(layout._BACKENDS, "service", service)
    real = config.load
    monkeypatch.setattr(config, "load", lambda: {**real(), "ocr_backend": "service"})
    return state


@pytest.fixture
def client(monkeypatch, clean_db):
    def enqueue(jobs):
        for iid, job in jobs.items():
            extraction.process_invoice(iid, job)
        return {iid: None for iid in jobs}
    monkeypatch.setattr(jobqueue, "enqueue", enqueue)
    with TestClient(main.app) as c:
        yield c


def _upload(client, data):
    r = client.post("/api/extract", files=[("files", ("scan.pdf", data, "application/pdf"))])
    return client.get(f"/api/invoices/{r.json()[0]['id']}").json()


def test_model_down_then_reextract_reuses_ocr(monkeypatch, client, ocr):
    calls = []
    good = fake_model(calls=calls)

    def items_pass_fails(parts, cfg, **kw):   # header pass works, then the model server goes away
        if kw["name"] == "invoice_line_items":
            raise providers.ExtractionError("Could not reach http://192.168.100.21:8083/v1: timed out")
        return good(parts, cfg, **kw)

    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", items_pass_fails)
    inv = _upload(client, scanned_pdf())
    assert inv["status"] == "error" and "Could not reach" in inv["error"]
    assert inv["data"] is None                      # the finished header pass was not kept
    assert inv["document"]["pages"][0]["source"] == "paddleocr" and inv["document"]["sha256"] == inv["sha256"]
    assert ocr["calls"] == 1

    calls.clear()
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", good)
    client.post(f"/api/invoices/{inv['id']}/reextract")
    inv = client.get(f"/api/invoices/{inv['id']}").json()
    assert ocr["calls"] == 1                        # OCR not redone
    assert sorted(c["name"] for c in calls) == ["invoice_header", "invoice_line_items"]   # both passes again
    assert inv["pages"][0]["ocr_reused"] is True
    assert inv["status"] == "validated", inv["validation"]["issues"]
    assert inv["validation"]["evidence"]["total"] == "matched"


def test_failed_ocr_page_is_redone(monkeypatch, client, ocr):
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model())
    ocr["down"] = True
    inv = _upload(client, scanned_pdf())
    assert inv["pages"][0]["source"] == "ocr_failed"
    assert any(i["code"] == "ocr_failed" for i in inv["validation"]["issues"])

    ocr["down"] = False
    client.post(f"/api/invoices/{inv['id']}/reextract")
    inv = client.get(f"/api/invoices/{inv['id']}").json()
    assert ocr["calls"] == 2                        # the failed page was OCR'd again
    assert inv["pages"][0]["source"] == "paddleocr" and "ocr_reused" not in inv["pages"][0]
    assert not any(i["code"] == "ocr_failed" for i in inv["validation"]["issues"])


def test_no_reuse_across_files_or_backends():
    from app.documents import load_pages
    pages = load_pages(scanned_pdf(), "application/pdf", {})
    prev = {"ocr_backend": "service", "sha256": "x",
            "pages": [{"page": 1, "source": "paddleocr", "blocks": [{"id": "p1-b1", "type": "text", "text": "old"}]}]}
    # same backend: reused
    doc, _ = layout.build(pages, {"ocr_backend": "service", "ocr_service_url": "http://127.0.0.1:9"}, prev)
    assert doc["pages"][0].get("reused") is True
    # another backend: not reused
    doc, _ = layout.build(pages, {"ocr_backend": "vl", "ocr_vl_base_url": "http://127.0.0.1:9", "request_timeout": "1"}, prev)
    assert not doc["pages"][0].get("reused")
    # another file: run() drops the previous result before OCR
    seen = {}
    def fake_build(pages, cfg, previous=None):
        seen["previous"] = previous
        raise RuntimeError("stop here")
    real = layout.build
    layout.build = fake_build
    try:
        with pytest.raises(RuntimeError):
            extraction.run(scanned_pdf(), "application/pdf", {"ocr_backend": "service"}, {"id": 1, "sha256": "other"},
                           previous_document=prev)
    finally:
        layout.build = real
    assert seen["previous"] is None
