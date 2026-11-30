"""Review policy (X-Review-Policy) and the invoice.validated webhook."""
import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import config, extraction, kafka_queue, main, providers, webhooks
from fixtures import fake_model, invoice_pdf


@pytest.fixture
def sent(monkeypatch):
    """Runs deliveries inline and records them instead of POSTing."""
    calls = []
    monkeypatch.setattr(webhooks, "_submit", lambda fn, *a: fn(*a))
    monkeypatch.setattr(webhooks, "RETRY_DELAYS", (0, 0, 0))

    def post(url, body, headers):
        calls.append({"url": url, "body": json.loads(body), "raw": body, "headers": headers})
        return httpx.Response(200)
    monkeypatch.setattr(webhooks, "_post", post)
    return calls


@pytest.fixture
def client(monkeypatch, clean_db, sent):
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model(calls=[]))

    def enqueue(jobs):
        for iid, job in jobs.items():
            extraction.process_invoice(iid, job)
        return {iid: None for iid in jobs}
    monkeypatch.setattr(kafka_queue, "enqueue", enqueue)
    config.update({"webhook_url": "http://receiver.test/hook", "webhook_secret": "whsec"})
    with TestClient(main.app) as c:
        yield c


def _upload(client, policy=None, pdf=None):
    headers = {"X-Owner": "user-1", **({"X-Review-Policy": policy} if policy else {})}
    r = client.post("/api/extract", files=[("files", ("f.pdf", pdf or invoice_pdf(), "application/pdf"))],
                    headers=headers, params={"allow_duplicates": "true"})
    return client.get(f"/api/invoices/{r.json()[0]['id']}").json()


def test_policy_auto_validates_clean_invoice_and_sends_event(client, sent):
    inv = _upload(client)
    assert inv["status"] == "validated" and inv["review_policy"] is None
    assert len(sent) == 1
    call = sent[0]
    assert call["url"] == "http://receiver.test/hook"
    assert call["headers"]["X-Event"] == "invoice.validated"
    expected = "sha256=" + hmac.new(b"whsec", call["raw"], hashlib.sha256).hexdigest()
    assert call["headers"]["X-Signature"] == expected
    body = call["body"]
    assert body["event"] == "invoice.validated"
    assert body["invoice"]["id"] == inv["id"] and body["invoice"]["owner"] == "user-1"
    assert body["invoice"]["data"]["invoice_number"] == inv["data"]["invoice_number"]
    assert client.get(f"/api/invoices/{inv['id']}").json()["webhook_error"] is None


def test_policy_always_waits_for_approval(client, sent):
    inv = _upload(client, "always")
    assert inv["status"] == "needs_review" and not sent
    # saving without approval keeps it in review
    saved = client.put(f"/api/invoices/{inv['id']}", json={"data": inv["data"]}, headers={"X-Owner": "user-1"}).json()
    assert saved["status"] == "needs_review" and not sent
    approved = client.post(f"/api/invoices/{inv['id']}/approve", headers={"X-Owner": "user-1"}).json()
    assert approved["status"] == "validated"
    assert len(sent) == 1 and sent[0]["body"]["invoice"]["status"] == "validated"
    client.post(f"/api/invoices/{inv['id']}/approve", headers={"X-Owner": "user-1"})
    assert len(sent) == 1                                     # already validated: no second event


def test_policy_never_validates_despite_errors(client, sent, monkeypatch):
    # a total that doesn't add up: the checks send it to review
    monkeypatch.setitem(providers.PROVIDERS, "openai_compatible", fake_model(total="1 259,13 EUR"))
    checked = _upload(client)
    assert checked["status"] == "needs_review" and not sent
    inv = _upload(client, "never")
    assert inv["status"] == "validated" and inv["validation"]["errors"] > 0
    assert len(sent) == 1 and sent[0]["body"]["invoice"]["id"] == inv["id"]


def test_failed_delivery_is_recorded(client, sent, monkeypatch):
    monkeypatch.setattr(webhooks, "_post", lambda *a: httpx.Response(500))
    inv = _upload(client)
    assert client.get(f"/api/invoices/{inv['id']}").json()["webhook_error"] == "HTTP 500"


def test_no_webhook_url_no_event(client, sent):
    config.update({"webhook_url": ""})
    _upload(client)
    assert not sent


def test_setting_default_policy(client, sent):
    config.update({"review_policy": "always"})
    assert _upload(client, "auto")["status"] == "validated"   # the header wins over the setting
    assert _upload(client)["status"] == "needs_review"        # no header: the setting
    config.update({"review_policy": "auto"})


def test_secret_is_masked_in_settings(client):
    assert client.get("/api/settings").json()["webhook_secret"].startswith("••••")
