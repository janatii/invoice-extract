"""Tenant isolation (X-Owner) and the optional API key, as used by the web front end."""
import pytest
from fastapi.testclient import TestClient

from app import extraction, kafka_queue, main, providers
from fixtures import fake_model, invoice_pdf


@pytest.fixture
def client(monkeypatch, clean_db):
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model(calls=[]))

    def enqueue(jobs):
        for iid, job in jobs.items():
            extraction.process_invoice(iid, job)
        return {iid: None for iid in jobs}
    monkeypatch.setattr(kafka_queue, "enqueue", enqueue)
    with TestClient(main.app) as c:
        yield c


def _upload(client, owner, data=None):
    r = client.post("/api/extract", files=[("files", ("f.pdf", data or invoice_pdf(), "application/pdf"))],
                    headers={"X-Owner": owner})
    assert r.status_code == 202
    return r.json()[0]


def test_owners_only_see_their_invoices(client):
    a = _upload(client, "user-a")
    assert a["owner"] == "user-a"
    ha, hb = {"X-Owner": "user-a"}, {"X-Owner": "user-b"}
    assert [r["id"] for r in client.get("/api/invoices", headers=ha).json()] == [a["id"]]
    assert client.get("/api/invoices", headers=hb).json() == []
    for method, path in [("get", ""), ("get", "/image"), ("post", "/approve"), ("post", "/reextract"), ("delete", "")]:
        assert getattr(client, method)(f"/api/invoices/{a['id']}{path}", headers=hb).status_code == 404
    assert client.get(f"/api/invoices/{a['id']}", headers=ha).status_code == 200
    assert sum(client.get("/api/counts", headers=ha).json().values()) == 1
    assert client.get("/api/counts", headers=hb).json() == {}
    # no X-Owner: admin view sees everything
    assert len(client.get("/api/invoices").json()) == 1


def test_same_file_is_not_a_duplicate_across_owners(client):
    pdf = invoice_pdf()
    first = _upload(client, "user-a", pdf)
    assert _upload(client, "user-a", pdf)["status"] == "duplicate"
    other = _upload(client, "user-b", pdf)
    assert other["id"] != first["id"] and other["status"] != "duplicate"
    # same invoice number from the same supplier is only a duplicate within one tenant
    issues = client.get(f"/api/invoices/{other['id']}", headers={"X-Owner": "user-b"}).json()["validation"]["issues"]
    assert not any("already" in (i.get("message") or "").lower() for i in issues)


def test_api_key(client, monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "s3cret")
    assert client.get("/api/invoices").status_code == 401
    assert client.get("/api/invoices", headers={"X-API-Key": "nope"}).status_code == 401
    assert client.get("/api/invoices", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert client.get("/api/invoices", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert client.get("/health").status_code == 200
