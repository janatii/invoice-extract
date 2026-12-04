"""Accounts, plans, the invoice counter and the engine proxy."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from webapp import config, db, main

H = {"X-Requested-With": "fetch"}


class FakeEngine:
    """Records requests; /api/extract accepts every file except ones named bad*.pdf / dup*.pdf."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.next_id = 1

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/extract":
            names = [part.split(b'filename="')[1].split(b'"')[0].decode()
                     for part in request.content.split(b"\r\n") if b'filename="' in part]
            out = []
            for n in names:
                if n.startswith("bad"):
                    out.append({"filename": n, "status": "rejected", "error": "Not a PDF"})
                elif n.startswith("dup"):
                    out.append({"filename": n, "status": "duplicate", "duplicate_of": 1})
                elif n.startswith("noqueue"):
                    out.append({"id": self.next_id, "filename": n, "status": "error", "error": "Queue unavailable"})
                    self.next_id += 1
                else:
                    out.append({"id": self.next_id, "filename": n, "status": "queued"})
                    self.next_id += 1
            return httpx.Response(202, json=out)
        if path == "/api/invoices" and request.method == "GET":
            return httpx.Response(200, json=[{"id": 7, "status": "validated"}, {"id": 8, "status": "needs_review"}])
        if path == "/api/invoices/7" and request.method == "GET":
            return httpx.Response(200, json={"id": 7, "owner": request.headers.get("x-owner"), "status": "validated",
                                             "invoice_number": "F-1", "data": {"invoice_number": "F-1"}})
        if path == "/api/invoices/8" and request.method == "GET":
            return httpx.Response(200, json={"id": 8, "status": "needs_review", "data": {}})
        if path.startswith("/api/"):
            return httpx.Response(200, json={"path": path, "owner": request.headers.get("x-owner")})
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def engine():
    return FakeEngine()


@pytest.fixture
def client(engine, monkeypatch):
    db.init()
    with db.conn() as c:
        c.execute("DELETE FROM accounts_sessions")
        c.execute("DELETE FROM accounts_users")
    monkeypatch.setattr(config, "SIGNUP_ENABLED", True)
    monkeypatch.setattr(config, "DEFAULT_PLAN", "free")
    with TestClient(main.app) as c:
        main.client = httpx.AsyncClient(transport=httpx.MockTransport(engine), base_url="http://engine",
                                        headers={"X-API-Key": "engine-key"})
        yield c


def signup(client, email="sara@atlas.ma", **extra):
    body = {"email": email, "password": "motdepasse1", "accept": True, "first_name": "Sara", **extra}
    r = client.post("/auth/signup", json=body, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


def upload(client, *names):
    files = [("files", (n, b"%PDF-1.4 fake", "application/pdf")) for n in names]
    return client.post("/api/extract", files=files, headers=H)


def test_signup_starts_on_free_plan_with_10_invoices(client):
    u = signup(client)
    assert u["plan"] == "free" and u["is_admin"]          # first account administers the install
    assert u["usage"] == {"plan_label": "Essai gratuit", "quota": 10, "period": None, "used": 0, "remaining": 10}
    second = TestClient(main.app)
    assert signup(second, "karim@souss.ma")["is_admin"] is False
    assert client.get("/auth/me").json()["email"] == "sara@atlas.ma"


def test_signup_validation(client):
    for body, code in [({"email": "x", "password": "motdepasse1", "accept": True}, 422),
                       ({"email": "a@b.ma", "password": "court", "accept": True}, 422),
                       ({"email": "a@b.ma", "password": "motdepasse1"}, 422),
                       ({"email": "a@b.ma", "password": "motdepasse1", "accept": True, "ice": "123"}, 422)]:
        assert client.post("/auth/signup", json=body, headers=H).status_code == code
    signup(client, "a@b.ma")
    assert client.post("/auth/signup", json={"email": "A@B.ma", "password": "motdepasse1", "accept": True},
                       headers=H).status_code == 409


def test_login_logout(client):
    signup(client)
    client.post("/auth/logout", headers=H)
    assert client.get("/auth/me").status_code == 401
    assert client.post("/auth/login", json={"email": "sara@atlas.ma", "password": "faux"}, headers=H).status_code == 401
    assert client.post("/auth/login", json={"email": "SARA@atlas.ma", "password": "motdepasse1"}, headers=H).status_code == 200
    assert client.get("/auth/me").status_code == 200


def test_csrf_header_required(client):
    assert client.post("/auth/signup", json={}).status_code == 403


def test_quota_counts_only_accepted_files(client, engine):
    signup(client)
    r = upload(client, "a.pdf", "b.pdf", "bad.pdf", "dup.pdf", "noqueue.pdf")
    assert r.status_code == 202
    assert client.get("/auth/me").json()["usage"]["used"] == 2   # rejected, duplicate, unqueued given back
    req = engine.requests[-1]
    assert req.headers["x-owner"].startswith("user-") and req.headers["x-api-key"] == "engine-key"


def test_free_plan_stops_at_10(client, engine):
    signup(client)
    assert upload(client, *[f"f{i}.pdf" for i in range(8)]).status_code == 202
    r = upload(client, "x.pdf", "y.pdf", "z.pdf")
    assert r.status_code == 402 and r.json()["code"] == "quota_exceeded"
    assert "2 factures" in r.json()["detail"]
    sent = len(engine.requests)
    assert upload(client, "x.pdf", "y.pdf").status_code == 202
    assert upload(client, "z.pdf").status_code == 402
    assert len(engine.requests) == sent + 1                       # refused uploads never reach the engine
    me = client.get("/auth/me").json()
    assert me["usage"]["remaining"] == 0 and me["invoices_total"] == 10


def test_engine_errors_give_invoices_back(client, engine, monkeypatch):
    signup(client)
    main.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"detail": "boom"})),
                                    base_url="http://engine")
    assert upload(client, "a.pdf").status_code == 500
    assert client.get("/auth/me").json()["usage"]["used"] == 0


def test_monthly_plan_resets(client):
    u = signup(client)
    db.update_user(u["id"], plan="essentiel", invoices_used=300)
    with db.conn() as c:
        c.execute("UPDATE accounts_users SET period_start='2026-01-15T00:00:00+00:00' WHERE id=?", (u["id"],))
    assert client.get("/auth/me").json()["usage"] == {"plan_label": "Essentiel", "quota": 300, "period": "month",
                                                      "used": 0, "remaining": 300}


def test_proxy_scopes_and_admin_routes(client, engine):
    signup(client)                                   # admin
    user = TestClient(main.app)
    u = signup(user, "karim@souss.ma")
    r = user.get("/api/invoices/5")
    assert r.json()["path"] == "/api/invoices/5" and r.json()["owner"] == f"user-{u['id']}"
    assert user.get("/api/settings").status_code == 403
    assert user.get("/api/queue").status_code == 403
    assert user.get("/api/whatever").status_code == 404
    assert client.get("/api/settings").json()["owner"] is None   # engine-wide: no tenant
    assert TestClient(main.app).get("/api/invoices").status_code == 401


def test_admin_manages_accounts(client):
    signup(client)
    user = TestClient(main.app)
    u = signup(user, "karim@souss.ma")
    assert user.get("/admin/users").status_code == 403
    assert user.post("/auth/plan-request", json={"plan": "pro"}, headers=H).json()["requested_plan"] == "pro"
    row = next(x for x in client.get("/admin/users").json() if x["id"] == u["id"])
    assert row["requested_plan"] == "pro"
    upd = client.put(f"/admin/users/{u['id']}", json={"plan": "pro"}, headers=H).json()
    assert upd["plan"] == "pro" and upd["requested_plan"] is None and upd["usage"]["quota"] == 1500
    created = client.post("/admin/users", json={"email": "compta@atlas.ma", "password": "motdepasse1", "plan": "onprem"},
                          headers=H).json()
    assert created["usage"]["quota"] is None
    assert client.delete(f"/admin/users/{created['id']}", headers=H).status_code == 200


def test_onprem_mode(client, monkeypatch):
    monkeypatch.setattr(config, "SIGNUP_ENABLED", False)
    monkeypatch.setattr(config, "MARKETING", False)
    monkeypatch.setattr(config, "DEFAULT_PLAN", "onprem")
    assert client.get("/auth/config").json()["signup"] is True     # bootstrap: first admin
    admin = signup(client)
    assert admin["is_admin"] and admin["usage"]["quota"] is None
    other = TestClient(main.app)
    assert other.post("/auth/signup", json={"email": "x@y.ma", "password": "motdepasse1", "accept": True},
                      headers=H).status_code == 403
    assert other.get("/", follow_redirects=False).headers["location"] == "/connexion"


def test_pages(client):
    assert "Paperlift" in client.get("/").text
    assert client.get("/app", follow_redirects=False).status_code == 302
    signup(client)
    assert client.get("/app").status_code == 200
    assert client.get("/inscription", follow_redirects=False).headers["location"] == "/app"
    assert json.loads(client.get("/health").text)["ok"] is True


def test_add_user_script(client, capsys):
    import add_user
    assert add_user.main(["admin", "Boss@Atlas.ma", "motdepasse1", "--plan", "onprem"]) == 0
    u = db.get_user_by_email("boss@atlas.ma")
    assert u["is_admin"] and u["plan"] == "onprem"
    assert client.post("/auth/login", json={"email": "boss@atlas.ma", "password": "motdepasse1"}, headers=H).status_code == 200
    # existing account: role and password updated, sessions ended
    assert add_user.main(["user", "boss@atlas.ma", "nouveaumdp2"]) == 0
    u = db.get_user_by_email("boss@atlas.ma")
    assert not u["is_admin"] and u["plan"] == "onprem"
    assert client.get("/auth/me").status_code == 401
    assert client.post("/auth/login", json={"email": "boss@atlas.ma", "password": "nouveaumdp2"}, headers=H).status_code == 200
    assert add_user.main(["admin", "pas-un-email", "motdepasse1"]) == 2
    assert add_user.main(["admin", "a@b.ma", "court"]) == 2
    assert "Compte" in capsys.readouterr().out


# ---------------------------------------------------------------- review policy + webhooks
from webapp import webhooks  # noqa: E402


@pytest.fixture
def receiver(monkeypatch):
    """Public-looking receiver: DNS answers a public IP, deliveries are captured, retries are instant."""
    got = []

    async def addresses(host):
        return {"hooks.example.com": ["93.184.216.34"], "internal.example.com": ["10.0.0.5"]}.get(host, ["127.0.0.1"])

    def handler(request):
        got.append(request)
        return httpx.Response(200)
    monkeypatch.setattr(webhooks, "_addresses", addresses)
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return got


def test_review_policy_header_follows_the_account_setting(client, engine):
    signup(client)
    upload(client, "a.pdf")
    assert engine.requests[-1].headers["x-review-policy"] == "always"     # default: verification on
    s = client.put("/auth/settings", json={"review_required": False}, headers=H).json()
    assert s["review_required"] is False
    upload(client, "b.pdf")
    assert engine.requests[-1].headers["x-review-policy"] == "never"
    assert client.get("/auth/me").json()["review_required"] is False


def test_webhook_url_rules(client, receiver):
    signup(client)
    for url in ["ftp://x", "pas une url", "http://localhost:8010/api", "http://internal.example.com/h",
                "http://169.254.169.254/latest"]:
        assert client.put("/auth/settings", json={"webhook_url": url}, headers=H).status_code == 422, url
    s = client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/facturo"}, headers=H).json()
    assert s["webhook_url"] == "https://hooks.example.com/facturo" and s["webhook_secret"].startswith("whsec_")
    old = s["webhook_secret"]
    assert client.post("/auth/settings/webhook-secret", headers=H).json()["webhook_secret"] != old
    assert "webhook_secret" not in client.get("/auth/me").json()          # never in admin lists either
    assert client.put("/auth/settings", json={"webhook_url": ""}, headers=H).json()["webhook_url"] is None


def test_webhook_test_button(client, receiver):
    signup(client)
    assert client.post("/auth/settings/webhook-test", headers=H).status_code == 422
    s = client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h"}, headers=H).json()
    r = client.post("/auth/settings/webhook-test", headers=H).json()
    assert r["ok"] and r["webhook_last_status"] == "ok"
    req = receiver[-1]
    assert req.headers["x-facturo-event"] == "invoice.test"
    assert req.headers["x-facturo-signature"] == webhooks.sign_payload(
        s["webhook_secret"], int(req.headers["x-facturo-timestamp"]), req.content)


def _engine_event(owner, invoice_id=7):
    return {"event": "invoice.validated", "sent_at": "2026-11-30T10:00:00+00:00",
            "invoice": {"id": invoice_id, "owner": owner, "status": "validated", "data": {"invoice_number": "F-1"}}}


def _post_event(client, owner, invoice_id=7):
    body = json.dumps(_engine_event(owner, invoice_id)).encode()
    return client.post("/internal/engine-events", content=body,
                       headers={"X-Signature": webhooks.sign(config.ENGINE_WEBHOOK_SECRET, body)})


def run_queue():
    import asyncio
    return asyncio.run(webhooks.process_due())


def _make_due(invoice_id=7):
    with db.conn() as c:
        c.execute("UPDATE accounts_webhook_deliveries SET next_attempt_at='2000-01-01T00:00:00+00:00' "
                  "WHERE invoice_id=? AND status='retrying'", (invoice_id,))


def test_engine_events_are_queued_then_sent_to_the_owner(client, receiver):
    u = signup(client)
    s = client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h"}, headers=H).json()
    body = json.dumps(_engine_event(f"user-{u['id']}")).encode()
    bad = client.post("/internal/engine-events", content=body, headers={"X-Signature": "sha256=nope"})
    assert bad.status_code == 401
    assert _post_event(client, f"user-{u['id']}").json() == {"forwarded": True}
    assert not receiver                                         # queued, not sent inline
    hist = {r["id"]: r for r in client.get("/api/invoices").json()}
    assert hist[7]["webhook"]["status"] == "pending" and hist[8]["webhook"] is None
    assert run_queue() == 1
    req = receiver[-1]
    sent = json.loads(req.content)
    assert sent["event"] == "invoice.validated" and sent["invoice"]["id"] == 7 and "owner" not in sent["invoice"]
    assert req.headers["x-facturo-signature"] == webhooks.sign_payload(
        s["webhook_secret"], int(req.headers["x-facturo-timestamp"]), req.content)
    hook = client.get("/api/invoices/7").json()["webhook"]
    assert hook["status"] == "sent" and hook["attempts"] == 1 and hook["sent_at"]
    assert client.get("/auth/settings").json()["webhook_last_status"] == "ok"
    # another tenant, or an account without a URL: nothing queued
    assert _post_event(client, "user-999").json() == {"forwarded": False}


def test_retry_schedule_then_error(client, receiver, monkeypatch):
    from datetime import datetime
    u = signup(client)
    client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h"}, headers=H)
    calls = []

    def failing(request):
        calls.append(request)
        return httpx.Response(500)
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(failing)))
    _post_event(client, f"user-{u['id']}")
    delays = []
    for _ in range(6):
        run_queue()
        d = db.get_delivery(u["id"], 7)
        if d["status"] == "retrying":
            gap = datetime.fromisoformat(d["next_attempt_at"]) - datetime.fromisoformat(d["last_attempt_at"])
            delays.append(int(gap.total_seconds()))
            assert run_queue() == 0                                 # not due yet
            _make_due()
    assert delays == [10, 60, 120, 300, 600]
    d = db.get_delivery(u["id"], 7)
    assert d["status"] == "error" and d["attempts"] == 6 and d["last_error"] == "HTTP 500" and len(calls) == 6
    run_queue()
    assert len(calls) == 6                                          # gave up
    assert client.get("/api/invoices").json()[0]["webhook"]["status"] == "error"


def test_timeout_is_retried_and_204_is_success(client, receiver, monkeypatch):
    u = signup(client)
    client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h"}, headers=H)
    answers = iter([httpx.ReadTimeout("slow"), httpx.Response(204)])

    def handler(request):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    _post_event(client, f"user-{u['id']}")
    run_queue()
    d = db.get_delivery(u["id"], 7)
    assert d["status"] == "retrying" and d["last_error"].startswith("Délai dépassé")
    _make_due()
    run_queue()
    assert db.get_delivery(u["id"], 7)["status"] == "sent"


def test_manual_send_from_history(client, receiver, monkeypatch):
    signup(client)
    assert client.post("/api/invoices/7/webhook", headers=H).status_code == 422      # no URL yet
    client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h"}, headers=H)
    assert client.post("/api/invoices/8/webhook", headers=H).status_code == 422      # not validated
    # never sent (webhook configured afterwards): manual send works, no automatic retries after it
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(502))))
    r = client.post("/api/invoices/7/webhook", headers=H).json()
    assert r["status"] == "error" and r["last_error"] == "HTTP 502" and r["next_attempt_at"] is None

    def ok(request):
        receiver.append(request)
        return httpx.Response(200)
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(ok)))
    r = client.post("/api/invoices/7/webhook", headers=H).json()
    assert r["status"] == "sent"
    sent = json.loads(receiver[-1].content)
    assert sent["invoice"]["id"] == 7 and sent["invoice"]["data"]["invoice_number"] == "F-1"
    assert "owner" not in sent["invoice"]
    assert client.post("/api/invoices/7/webhook", headers=H).status_code == 409      # already sent
    assert client.post("/api/invoices/7/webhook").status_code == 403                 # CSRF header required



# ---------------------------------------------------------------- receiver authentication

def _set_auth(client, auth):
    return client.put("/auth/settings", json={"webhook_url": "https://hooks.example.com/h", "webhook_auth": auth},
                      headers=H)


def _test_send(client):
    return client.post("/auth/settings/webhook-test", headers=H).json()


def test_signature_includes_timestamp(client, receiver):
    import time
    signup(client)
    s = _set_auth(client, {"type": "none"}).json()
    assert _test_send(client)["ok"]
    req = receiver[-1]
    ts = int(req.headers["x-facturo-timestamp"])
    assert abs(time.time() - ts) < 60
    expected = webhooks.sign(s["webhook_secret"], f"{ts}.".encode() + req.content)
    assert req.headers["x-facturo-signature"] == expected
    assert "authorization" not in req.headers


def test_bearer_basic_and_custom_header(client, receiver):
    import base64
    signup(client)
    s = _set_auth(client, {"type": "bearer", "token": "tok-123"}).json()
    assert s["webhook_auth"] == {"type": "bearer", "token": webhooks.MASK}        # never sent back in clear
    _test_send(client)
    assert receiver[-1].headers["authorization"] == "Bearer tok-123"
    # saving again with the mask keeps the stored token
    _set_auth(client, {"type": "bearer", "token": webhooks.MASK})
    _test_send(client)
    assert receiver[-1].headers["authorization"] == "Bearer tok-123"

    _set_auth(client, {"type": "basic", "username": "erp", "password": "p@ss:1"})
    _test_send(client)
    assert receiver[-1].headers["authorization"] == "Basic " + base64.b64encode(b"erp:p@ss:1").decode()

    s = _set_auth(client, {"type": "header", "header_name": "X-Api-Key", "header_value": "k-9"}).json()
    assert s["webhook_auth"]["header_name"] == "X-Api-Key" and s["webhook_auth"]["header_value"] == webhooks.MASK
    _test_send(client)
    assert receiver[-1].headers["x-api-key"] == "k-9" and "authorization" not in receiver[-1].headers

    assert _set_auth(client, {"type": "none"}).json()["webhook_auth"] == {"type": "none"}
    _test_send(client)
    assert "x-api-key" not in receiver[-1].headers


def test_auth_validation(client, receiver):
    signup(client)
    for auth, msg in [({"type": "bearer"}, "jeton"),
                      ({"type": "basic", "username": "u"}, "mot de passe"),
                      ({"type": "header", "header_name": "Content-Type", "header_value": "x"}, "réservé"),
                      ({"type": "header", "header_name": "X-Facturo-Signature", "header_value": "x"}, "réservé"),
                      ({"type": "header", "header_name": "bad name", "header_value": "x"}, "invalide"),
                      ({"type": "header", "header_name": "X-K", "header_value": "a\r\nX-Evil: 1"}, "retour"),
                      ({"type": "oauth2", "token_url": "https://hooks.example.com/t"}, "client_id"),
                      ({"type": "oauth2", "token_url": "http://internal.example.com/t", "client_id": "a",
                        "client_secret": "b"}, "privé"),
                      ({"type": "kerberos"}, "inconnu")]:
        r = _set_auth(client, auth)
        assert r.status_code == 422 and msg in r.json()["detail"], (auth, r.text)
    # a mask can't be used to invent a secret for a new type
    assert _set_auth(client, {"type": "bearer", "token": webhooks.MASK}).status_code == 422


def test_oauth2_client_credentials(client, receiver, monkeypatch):
    signup(client)
    issued, seen = [], []

    def handler(request):
        if request.url.path == "/oauth/token":
            issued.append(request)
            return httpx.Response(200, json={"access_token": f"at-{len(issued)}", "expires_in": 3600})
        seen.append(request)
        return httpx.Response(401 if len(seen) == 2 else 200)
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    s = _set_auth(client, {"type": "oauth2", "token_url": "https://hooks.example.com/oauth/token",
                           "client_id": "facturo", "client_secret": "cs-1", "scope": "invoices.write"}).json()
    assert s["webhook_auth"]["client_secret"] == webhooks.MASK and s["webhook_auth"]["client_auth"] == "basic"
    assert _test_send(client)["ok"]
    tok_req = issued[0]
    assert b"grant_type=client_credentials" in tok_req.content and b"scope=invoices.write" in tok_req.content
    assert tok_req.headers["authorization"].startswith("Basic ")
    assert seen[0].headers["authorization"] == "Bearer at-1"
    assert not _test_send(client)["ok"]                    # receiver said 401: token forgotten
    assert len(issued) == 1                                # (the cached token was used for that call)
    assert _test_send(client)["ok"]
    assert len(issued) == 2 and seen[-1].headers["authorization"] == "Bearer at-2"
    # client credentials in the form body instead
    _set_auth(client, {"type": "oauth2", "token_url": "https://hooks.example.com/oauth/token", "client_id": "facturo",
                       "client_secret": webhooks.MASK, "client_auth": "body"})
    _test_send(client)
    assert b"client_secret=cs-1" in issued[-1].content and "authorization" not in issued[-1].headers


def test_oauth2_token_failure_is_reported(client, receiver, monkeypatch):
    signup(client)
    monkeypatch.setattr(webhooks, "client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": "invalid_client"}))))
    _set_auth(client, {"type": "oauth2", "token_url": "https://hooks.example.com/oauth/token", "client_id": "a",
                       "client_secret": "b"})
    r = _test_send(client)
    assert not r["ok"] and "OAuth2" in r["error"] and "400" in r["error"]



def test_developer_docs_need_an_account(client):
    assert client.get("/docs", follow_redirects=False).headers["location"] == "/connexion"
    signup(client)
    r = client.get("/docs")
    assert r.status_code == 200 and "X-Facturo-Signature" in r.text and "invoice.validated" in r.text



def test_developer_docs_languages(client):
    signup(client)
    assert "Recevoir vos factures" in client.get("/docs/fr").text
    en = client.get("/docs/en")
    assert en.status_code == 200 and "Receive your invoices in your ERP" in en.text and 'lang="en"' in en.text
    client.cookies.set("docs_lang", "en", path="/docs")
    assert "Receive your invoices" in client.get("/docs").text      # remembered choice
    client.cookies.set("docs_lang", "fr", path="/docs")
    assert "Recevoir vos factures" in client.get("/docs").text
    assert client.get("/docs/de").status_code == 404
    assert TestClient(main.app).get("/docs/en", follow_redirects=False).status_code == 302


# ---------------------------------------------------------------- public API (/v1)

class ApiEngine(FakeEngine):
    """Adds invoice 9 (still processing) and lets PUT/approve change invoice 8."""

    def __init__(self):
        super().__init__()
        self.inv8 = {"id": 8, "status": "needs_review", "data": {"invoice_number": "F-8"},
                     "validation": {"status": "needs_review", "errors": 1, "warnings": 0, "checks": {},
                                    "issues": [{"code": "x", "severity": "error", "message": "m", "fields": []}]}, "owner": "user-1",
                     "image_path": "secret.pdf", "raw_output": "..."}

    def __call__(self, request):
        path, m = request.url.path, request.method
        if path == "/api/invoices/9":
            self.requests.append(request)
            return httpx.Response(200, json={"id": 9, "status": "processing"})
        if path == "/api/invoices/8":
            self.requests.append(request)
            if m == "PUT":
                self.inv8 = {**self.inv8, "data": json.loads(request.content)["data"], "edited": True}
            return httpx.Response(200, json=self.inv8)
        if path == "/api/invoices/404":
            return httpx.Response(404, json={"detail": "Not found"})
        if path == "/api/invoices/8/approve":
            self.requests.append(request)
            self.inv8 = {**self.inv8, "status": "validated", "reviewed_by": request.headers.get("x-forwarded-user")}
            return httpx.Response(200, json=self.inv8)
        return super().__call__(request)


@pytest.fixture
def api(client, engine, monkeypatch):
    eng = ApiEngine()
    main.client = httpx.AsyncClient(transport=httpx.MockTransport(eng), base_url="http://engine")
    signup(client)
    r = client.post("/auth/api-clients", json={"name": "ERP Sage"}, headers=H)
    assert r.status_code == 201, r.text
    created = r.json()
    anon = TestClient(main.app)   # no session cookie: the token alone must work
    anon.headers["Authorization"] = f"Bearer {created['token']}"
    return anon, eng, created


def test_api_client_lifecycle(client):
    signup(client)
    assert client.post("/auth/api-clients", json={"name": ""}, headers=H).status_code == 422
    c = client.post("/auth/api-clients", json={"name": "ERP"}, headers=H).json()
    assert c["token"].startswith(c["client_id"] + "_") and c["client_id"].startswith("pl_")
    listed = client.get("/auth/api-clients").json()
    assert [x["name"] for x in listed] == ["ERP"] and "token" not in listed[0]
    anon = TestClient(main.app)
    assert anon.get("/v1/usage", headers={"X-API-Key": c["token"]}).json()["client"]["name"] == "ERP"
    assert client.get("/auth/api-clients").json()[0]["last_used_at"]
    assert client.delete(f"/auth/api-clients/{c['id']}", headers=H).status_code == 200
    r = anon.get("/v1/usage", headers={"X-API-Key": c["token"]})
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert client.get("/auth/api-clients").json() == []


def test_api_rejects_missing_or_bad_token(client):
    anon = TestClient(main.app)
    assert anon.get("/v1/invoices").status_code == 401
    assert anon.get("/v1/invoices", headers={"Authorization": "Bearer pl_nope_x"}).status_code == 401
    signup(client)   # a session cookie is not enough for /v1
    assert client.get("/v1/invoices").status_code == 401


def test_api_submit_counts_quota(api):
    anon, eng, _ = api
    files = [("file", ("a.pdf", b"%PDF", "application/pdf")), ("files", ("bad.pdf", b"x", "application/pdf"))]
    r = anon.post("/v1/invoices", files=files)   # no X-Requested-With needed
    assert r.status_code == 202, r.text
    out = r.json()
    assert out[0]["status"] == "queued" and out[0]["links"]["data"] == f"/v1/invoices/{out[0]['id']}/data"
    assert out[1]["status"] == "rejected"
    sent = [q for q in eng.requests if q.url.path == "/api/extract"][-1]
    assert sent.headers["x-owner"] == f"user-{db.get_user_by_email('sara@atlas.ma')['id']}" and "API: ERP Sage" in sent.headers["x-forwarded-user"]
    assert anon.get("/v1/usage").json()["used"] == 1
    assert anon.post("/v1/invoices").status_code == 422


def test_api_status_and_data(api):
    anon, _, _ = api
    s = anon.get("/v1/invoices/8").json()
    assert s["status"] == "needs_review" and s["validation"]["errors"] == 1 and s["validation"]["issues"][0]["code"] == "x"
    assert "checks" not in s["validation"]
    assert "owner" not in s and "image_path" not in s and "data" not in s
    d = anon.get("/v1/invoices/8/data").json()
    assert d["data"] == {"invoice_number": "F-8"} and d["validation"]["status"] == "needs_review"
    r = anon.get("/v1/invoices/9/data")
    assert r.status_code == 409 and r.json()["code"] == "not_ready" and r.headers["retry-after"]
    assert anon.get("/v1/invoices/404").status_code == 404
    assert [x["id"] for x in anon.get("/v1/invoices?status=validated").json()] == [7, 8]


def test_api_validate_with_corrections(api):
    anon, eng, _ = api
    r = anon.post("/v1/invoices/8/validate", json={"data": {"invoice_number": "F-8b"}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "validated" and out["data"] == {"invoice_number": "F-8b"}
    assert "API: ERP Sage" in out["reviewed_by"]
    assert [q.method for q in eng.requests if q.url.path.startswith("/api/invoices/8")][-2:] == ["PUT", "POST"]
    assert anon.post("/v1/invoices/9/validate").status_code == 409
    assert anon.post("/v1/invoices/8/validate", json={"data": "x"}).status_code == 422


def test_api_validate_check_only(api):
    anon, eng, _ = api
    out = anon.post("/v1/invoices/8/validate", json={"data": {"invoice_number": "F-9"}, "approve": False}).json()
    assert out["status"] == "needs_review"
    assert not any(q.url.path.endswith("/approve") for q in eng.requests)
