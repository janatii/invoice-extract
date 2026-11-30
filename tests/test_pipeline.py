"""Stages 1-5 end to end with a fake model, verification rules, and the review API."""
import copy

import pytest
from fastapi.testclient import TestClient

from app import config, db, extraction, kafka_queue, main, providers, verification
from fixtures import blurry_png, fake_model, invoice_pdf, scanned_pdf


@pytest.fixture
def model(monkeypatch):
    calls = []
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model(calls=calls))
    return calls


@pytest.fixture
def client(monkeypatch, clean_db, model):
    """API client whose 'Kafka' runs each job synchronously."""
    def enqueue(jobs):
        for iid, job in jobs.items():
            extraction.process_invoice(iid, job)
        return {iid: None for iid in jobs}
    monkeypatch.setattr(kafka_queue, "enqueue", enqueue)
    with TestClient(main.app) as c:
        yield c


def _upload(client, data: bytes, name="facture.pdf", mime="application/pdf", **params):
    r = client.post("/api/extract", files=[("files", (name, data, mime))], params=params)
    assert r.status_code == 202
    return r.json()[0]


# ---------------------------------------------------------------- pipeline

def test_digital_invoice_validated_with_evidence(client, model):
    inv = _upload(client, invoice_pdf())
    inv = client.get(f"/api/invoices/{inv['id']}").json()
    assert inv["status"] == "validated", inv["validation"]["issues"]
    d = inv["data"]
    assert d["invoice_number"] == "F-2026-0042" and d["invoice_date"] == "2026-03-15"
    assert d["total"] == 1159.13 and d["subtotal"] == 975 and d["currency"] == "EUR"
    assert [t["rate"] for t in d["taxes"]] == [20, 5.5]
    assert [(i["reference"], i["quantity"], i["amount"]) for i in d["line_items"]] == [("A-100", 2, 900), ("B-200", 3, 75)]
    # original printed value next to the normalized one, with page/box evidence
    src = inv["sources"]["total"]
    assert src["original_value"] == "1 159,13 EUR" and src["normalized_value"] == 1159.13
    assert src["evidence"][0]["page"] == 1 and len(src["evidence"][0]["bbox"]) == 4
    assert inv["sources"]["line_items[1]"]["evidence"][0]["row"] == 2
    v = inv["validation"]
    for check in ("line_math", "subtotal_vs_lines", "vat_math", "total_math", "tax_id_format", "vat_rate_known"):
        assert v["checks"][check] == "pass", check
    assert v["field_confidence"]["total"] >= 0.9 and v["confidence"] >= 0.8
    assert [c["name"] for c in model] == ["invoice_header", "invoice_line_items"]
    assert model[0]["images"] == 0  # digital page: text only
    assert inv["pages"][0]["source"] == "native" and inv["document"]["pages"][0]["blocks"]
    assert inv["stage"] is None and inv["attempts"] == 1 and inv["sha256"]


def test_wrong_total_goes_to_review(monkeypatch, client):
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model(total="1 259,13 EUR"))
    inv = _upload(client, invoice_pdf(total="1 259,13 EUR"))
    v = client.get(f"/api/invoices/{inv['id']}").json()["validation"]
    assert v["status"] == "needs_review" and v["checks"]["total_math"] == "fail"
    assert any(i["code"] == "total_math" and i["severity"] == "error" for i in v["issues"])
    assert v["field_confidence"]["total"] < 0.8  # read correctly, but the arithmetic fails


def test_scanned_invoice_without_ocr_sends_image(client, model):
    inv = _upload(client, scanned_pdf())
    inv = client.get(f"/api/invoices/{inv['id']}").json()
    assert model[0]["images"] == 1 and "p1-image" in model[0]["prompt"]
    assert inv["pages"][0]["kind"] == "scanned" and inv["pages"][0]["source"] == "image"
    # the fake model can't cite blocks without text, so values are unverifiable and need review
    assert inv["status"] == "needs_review"
    assert inv["validation"]["evidence"]["total"] == "unverifiable"


def test_blurry_photo_flagged(client):
    inv = _upload(client, blurry_png(), "photo.png", "image/png")
    v = client.get(f"/api/invoices/{inv['id']}").json()["validation"]
    assert any(i["code"] == "quality_blurry" for i in v["issues"])


def test_duplicates(client):
    first = _upload(client, invoice_pdf())
    dup = _upload(client, invoice_pdf())
    assert dup["status"] == "duplicate" and dup["duplicate_of"] == first["id"]
    # same invoice re-scanned: different bytes, same supplier + number -> flagged by verification
    rescan = _upload(client, invoice_pdf() + b"\n% rescanned")
    v = client.get(f"/api/invoices/{rescan['id']}").json()["validation"]
    assert v["status"] == "needs_review" and any(i["code"] == "duplicate_invoice" for i in v["issues"])
    forced = _upload(client, invoice_pdf(), allow_duplicates="true")
    assert forced["id"] not in (first["id"], rescan["id"])


def test_rejects_corrupt_upload(client):
    r = _upload(client, b"%PDF-1.4 broken", "broken.pdf")
    assert r["status"] == "rejected" and "Corrupt" in r["error"]


def test_review_edit_records_corrections_and_approve(client):
    inv = client.get(f"/api/invoices/{_upload(client, invoice_pdf())['id']}").json()
    data = copy.deepcopy(inv["data"])
    data["purchase_order"] = "PO-77"
    data["total"] = 1000
    r = client.put(f"/api/invoices/{inv['id']}", json={"data": data}, auth=("alice", "pw"))
    assert r.status_code == 200
    saved = r.json()
    assert saved["edited"] and saved["data"]["purchase_order"] == "PO-77"
    assert saved["status"] == "needs_review"  # total no longer adds up
    assert saved["validation"]["field_confidence"]["purchase_order"] == 1.0
    rows = client.get("/api/corrections", params={"invoice_id": inv["id"]}).json()
    by_field = {r["field"]: r for r in rows}
    assert by_field["total"]["model_value"] == 1159.13 and by_field["total"]["corrected_value"] == 1000
    assert by_field["purchase_order"]["model_value"] is None and by_field["total"]["reviewer"] == "alice"
    approved = client.post(f"/api/invoices/{inv['id']}/approve", auth=("alice", "pw")).json()
    assert approved["status"] == "validated" and approved["reviewed_by"] == "alice"
    assert client.get("/api/invoices", params={"status": "validated"}).json()[0]["id"] == inv["id"]
    assert "invoice_jobs_total" in client.get("/metrics/").text


def test_reextract_supersedes_old_job(client):
    inv = _upload(client, invoice_pdf())
    old_job = db.job_id(inv["id"])
    client.post(f"/api/invoices/{inv['id']}/reextract")
    assert db.job_id(inv["id"]) != old_job
    assert extraction.process_invoice(inv["id"], old_job) is None  # stale message is skipped
    assert client.get(f"/api/invoices/{inv['id']}").json()["attempts"] == 2


def test_model_error_kept_as_error(monkeypatch, client):
    def boom(*a, **k):
        raise providers.ExtractionError("Model server returned 500", raw="oops")
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", boom)
    inv = client.get(f"/api/invoices/{_upload(client, invoice_pdf())['id']}").json()
    assert inv["status"] == "error" and "500" in inv["error"] and inv["stage"] is None


# ---------------------------------------------------------------- verification rules

BASE = {
    "document_type": "invoice", "invoice_number": "1", "invoice_date": "2026-03-01", "currency": "EUR",
    "language": "fr", "vendor": {"name": "V"}, "customer": {"name": "C"},
    "line_items": [{"quantity": 2, "unit_price": 50, "amount": 100, "tax_rate": 20}],
    "subtotal": 100, "taxes": [{"label": "TVA", "rate": 20, "base": 100, "amount": 20}], "total": 120,
}


def _verify(**changes):
    d = copy.deepcopy(BASE)
    d.update(changes)
    return verification.verify(d, {}, None, invoice_id=None, cfg=config.load())


def test_rules_consistent_invoice():
    v = _verify()
    assert v["checks"]["total_math"] == "pass" and v["checks"]["vat_math"] == "pass"
    # no document text was given, so only the evidence-based low-confidence error may remain
    assert {i["code"] for i in v["issues"] if i["severity"] == "error"} <= {"low_confidence"}


def test_rules_discount_and_shipping_variants():
    assert _verify(discount=10, taxes=[{"label": "TVA", "rate": 20, "base": 90, "amount": 18}],
                   total=108)["checks"]["total_math"] == "pass"
    assert _verify(shipping=5, taxes=[{"label": "TVA", "rate": 20, "base": 105, "amount": 21}],
                   total=126)["checks"]["total_math"] == "pass"
    v = _verify(line_items=[{"quantity": 2, "unit_price": 50, "discount": 10, "amount": 90}], subtotal=90,
                taxes=[{"label": "TVA", "rate": 20, "base": 90, "amount": 18}], total=108)
    assert v["checks"]["line_math"] == "pass"


def test_rules_multiple_rates_without_bases():
    v = _verify(line_items=[{"quantity": 1, "unit_price": 100, "amount": 100, "tax_rate": 20},
                            {"quantity": 1, "unit_price": 50, "amount": 50, "tax_rate": 5.5}],
                subtotal=150, taxes=[{"label": "TVA 20", "rate": 20, "amount": 20},
                                     {"label": "TVA 5,5", "rate": 5.5, "amount": 2.75}], total=172.75)
    assert v["checks"]["vat_math"] == "pass" and v["checks"]["total_math"] == "pass"


def test_rules_exemption_and_missing_tax():
    exempt = _verify(taxes=[], total=100, notes="TVA non applicable, art. 293 B du CGI")
    assert exempt["checks"]["total_math"] == "pass"
    missing = _verify(taxes=[], total=120)
    assert missing["checks"]["total_math"] == "fail" and "no tax lines" in missing["issues"][0]["message"]


def test_rules_bad_vat_and_unknown_rate():
    v = _verify(taxes=[{"label": "TVA", "rate": 19, "base": 100, "amount": 20}])
    assert v["checks"]["vat_math"] == "fail"
    assert any(i["code"] == "vat_rate_known" for i in v["issues"])


def test_rules_mandatory_dates_parties():
    v = _verify(invoice_number=None, due_date="2026-02-01", vendor={"name": "X", "vat_number": "FR00123456789"},
                customer={"name": "Y", "vat_number": "FR00123456789"})
    codes = {i["code"] for i in v["issues"]}
    assert {"mandatory_fields", "dates", "conflict_parties", "tax_id_format"} <= codes
    assert v["status"] == "needs_review" and v["field_confidence"]["invoice_number"] == 0.0


def test_rules_currency_conflict():
    d = copy.deepcopy(BASE)
    v = verification.verify(d, {"total": {"original_value": "$120.00", "evidence": []}}, None,
                            invoice_id=None, cfg=config.load())
    assert v["checks"]["currency"] == "fail"


def test_rules_rounding_tolerance():
    v = _verify(line_items=[{"quantity": 3, "unit_price": 33.33, "amount": 99.99}], subtotal=99.99,
                taxes=[{"label": "TVA", "rate": 20, "base": 99.99, "amount": 20.00}], total=119.99)
    assert v["checks"]["line_math"] == "pass" and v["checks"]["vat_math"] == "pass" and v["checks"]["total_math"] == "pass"
