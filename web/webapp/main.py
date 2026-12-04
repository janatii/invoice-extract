"""Paperlift web front end: public site, accounts (plan + invoice counter) and the app UI.

Everything about invoices is delegated to the extraction engine (the `backend/` project) over HTTP:
/api/* calls from a signed-in browser are forwarded with the engine's API key and an `X-Owner`
header naming the account, so each account only sees its own invoices. Uploads first take invoices
from the account's allowance; files the engine doesn't accept are given back.
"""
import asyncio
import contextlib
import hmac
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import config, db, plans, webhooks

STATIC = Path(__file__).resolve().parent.parent / "static"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
log = logging.getLogger("web")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global client
    db.init()
    headers = {"X-API-Key": config.BACKEND_API_KEY} if config.BACKEND_API_KEY else {}
    client = httpx.AsyncClient(base_url=config.BACKEND_URL, headers=headers, timeout=config.BACKEND_TIMEOUT)
    worker = asyncio.create_task(webhooks.run_queue()) if config.WEBHOOK_WORKER else None
    yield
    if worker:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
    await client.aclose()


app = FastAPI(title="Paperlift web", lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    """State-changing calls must come from our own scripts: a cross-site form can't set this header."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith(("/api/", "/auth/", "/admin/")):
        if request.headers.get("x-requested-with") != "fetch":
            return JSONResponse({"detail": "Requête refusée"}, status_code=403)
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        # Revalidate on every load (ETag makes it cheap): after a deploy, a page and a script from
        # different versions would break the app.
        response.headers["Cache-Control"] = "no-cache"
    return response


# ---------------------------------------------------------------- sessions

def current_user(request: Request) -> dict | None:
    return db.session_user(request.cookies.get(config.COOKIE_NAME))


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(401, "Connexion requise")
    return user


def require_admin(user: dict = Depends(require_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Réservé aux administrateurs")
    return user


def _set_session(response: Response, user_id: int) -> None:
    response.set_cookie(config.COOKIE_NAME, db.new_session(user_id), max_age=config.SESSION_DAYS * 86400,
                        httponly=True, samesite="lax", secure=config.COOKIE_SECURE, path="/")


def _clean(v, n=200) -> str | None:
    v = (str(v).strip() if v is not None else "")[:n]
    return v or None


# ---------------------------------------------------------------- auth

@app.get("/auth/config")
def auth_config():
    """What the sign-up and login pages should offer."""
    return {"signup": config.SIGNUP_ENABLED or db.count_users() == 0, "marketing": config.MARKETING,
            "default_plan": config.DEFAULT_PLAN, "plans": plans.public()}


@app.post("/auth/signup")
def signup(response: Response, body: dict = Body(...)):
    first_account = db.count_users() == 0
    if not config.SIGNUP_ENABLED and not first_account:
        raise HTTPException(403, "Les inscriptions sont fermées. Contactez votre administrateur.")
    email = (_clean(body.get("email")) or "").lower()
    password = str(body.get("password") or "")
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Adresse e-mail invalide")
    if len(password) < 8 or not any(ch.isdigit() for ch in password):
        raise HTTPException(422, "Le mot de passe doit contenir au moins 8 caractères, dont un chiffre")
    if not body.get("accept"):
        raise HTTPException(422, "Veuillez accepter les conditions d'utilisation")
    ice = re.sub(r"\D", "", str(body.get("ice") or ""))
    if ice and len(ice) != 15:
        raise HTTPException(422, "L'ICE doit comporter 15 chiffres")
    if db.get_user_by_email(email):
        raise HTTPException(409, "Un compte existe déjà avec cette adresse")
    user = db.create_user(
        email, password, plan=config.DEFAULT_PLAN, is_admin=first_account or email in config.ADMIN_EMAILS,
        first_name=_clean(body.get("first_name"), 80), last_name=_clean(body.get("last_name"), 80),
        company=_clean(body.get("company")), ice=ice or None, phone=_clean(body.get("phone"), 40))
    _set_session(response, user["id"])
    return db.public_user(user)


@app.post("/auth/login")
def login(response: Response, body: dict = Body(...)):
    user = db.get_user_by_email(str(body.get("email") or ""))
    if not user or not db.check_password(str(body.get("password") or ""), user["password_hash"]):
        raise HTTPException(401, "E-mail ou mot de passe incorrect")
    _set_session(response, user["id"])
    return db.public_user(db.get_user(user["id"]))


@app.post("/auth/logout")
def logout(request: Request, response: Response):
    db.end_session(request.cookies.get(config.COOKIE_NAME))
    response.delete_cookie(config.COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/auth/me")
def me(user: dict = Depends(require_user)):
    return db.public_user(user)


@app.post("/auth/plan-request")
def plan_request(body: dict = Body(...), user: dict = Depends(require_user)):
    """The user asks for another plan; an admin applies it (no online payment here)."""
    plan = body.get("plan")
    if plan not in plans.PLANS or plan == user["plan"]:
        raise HTTPException(422, "Formule invalide")
    return db.public_user(db.update_user(user["id"], requested_plan=plan))


# ---------------------------------------------------------------- account settings

def _settings(user: dict) -> dict:
    return {"review_required": bool(user["review_required"]), "webhook_url": user.get("webhook_url"),
            "webhook_secret": user.get("webhook_secret"), "webhook_last_at": user.get("webhook_last_at"),
            "webhook_last_status": user.get("webhook_last_status"),
            "webhook_auth": webhooks.public_auth(webhooks.load_auth(user))}


@app.get("/auth/settings")
def get_account_settings(user: dict = Depends(require_user)):
    return _settings(user)


@app.put("/auth/settings")
async def put_account_settings(body: dict = Body(...), user: dict = Depends(require_user)):
    """{"review_required": bool, "webhook_url": "https://..." | "", "webhook_auth": {"type": ..., ...}}:
    any key may be left out. In webhook_auth, a secret sent back as the mask keeps the stored value."""
    fields = {}
    if "review_required" in body:
        fields["review_required"] = bool(body["review_required"])
    if "webhook_url" in body:
        url = (body.get("webhook_url") or "").strip()
        if url:
            try:
                fields["webhook_url"] = await webhooks.check_url(url)
            except webhooks.WebhookError as e:
                raise HTTPException(422, str(e)) from e
            if not user.get("webhook_secret"):
                fields["webhook_secret"] = webhooks.new_secret()
        else:
            fields.update(webhook_url=None, webhook_last_at=None, webhook_last_status=None)
    if "webhook_auth" in body:
        try:
            auth = await webhooks.clean_auth(body.get("webhook_auth") or {}, webhooks.load_auth(user))
        except webhooks.WebhookError as e:
            raise HTTPException(422, str(e)) from e
        fields["webhook_auth"] = json.dumps(auth)
        webhooks.forget_token(user["id"])
    return _settings(db.update_user(user["id"], **fields))


@app.post("/auth/settings/webhook-secret")
def rotate_webhook_secret(user: dict = Depends(require_user)):
    return _settings(db.update_user(user["id"], webhook_secret=webhooks.new_secret()))


@app.post("/auth/settings/webhook-test")
async def test_webhook(user: dict = Depends(require_user)):
    """Send one invoice.test event now and report the receiver's answer."""
    if not user.get("webhook_url"):
        raise HTTPException(422, "Enregistrez d'abord une URL de webhook")
    error = await webhooks.send(user, webhooks.sample_event())
    db.update_user(user["id"], webhook_last_at=db.iso(db.now()), webhook_last_status=error or "ok")
    return {"ok": error is None, "error": error, **_settings(db.get_user(user["id"]))}


@app.get("/auth/api-clients")
def get_api_clients(user: dict = Depends(require_user)):
    return db.list_api_clients(user["id"])


@app.post("/auth/api-clients", status_code=201)
def create_api_client(body: dict = Body(...), user: dict = Depends(require_user)):
    """{"name": "ERP Sage"} -> the client and its token. The token is returned only here, once."""
    name = _clean(body.get("name"), 80)
    if not name:
        raise HTTPException(422, "Donnez un nom au client API")
    try:
        out, token = db.create_api_client(user["id"], name)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return {**out, "token": token}


@app.delete("/auth/api-clients/{client_pk}")
def revoke_api_client(client_pk: int, user: dict = Depends(require_user)):
    if not db.revoke_api_client(user["id"], client_pk):
        raise HTTPException(404, "Client introuvable")
    return {"revoked": client_pk}


@app.post("/internal/engine-events", status_code=202)
async def engine_event(request: Request):
    """invoice.validated events from the engine, forwarded to the owning account's webhook."""
    raw = await request.body()
    secret = config.ENGINE_WEBHOOK_SECRET
    if secret:
        given = request.headers.get("x-signature", "")
        if not hmac.compare_digest(given, webhooks.sign(secret, raw)):
            raise HTTPException(401, "Bad signature")
    elif (request.client.host if request.client else "") not in ("127.0.0.1", "::1"):
        raise HTTPException(401, "Engine events need ENGINE_WEBHOOK_SECRET")
    try:
        event = json.loads(raw)
    except ValueError as e:
        raise HTTPException(400, "Invalid JSON") from e
    owner = str((event.get("invoice") or {}).get("owner") or "")
    m = re.fullmatch(r"user-(\d+)", owner)
    user = db.get_user(int(m.group(1))) if m else None
    if not user or not user.get("webhook_url"):
        return {"forwarded": False}
    invoice_id = (event.get("invoice") or {}).get("id")
    if not isinstance(invoice_id, int):
        raise HTTPException(400, "Event without invoice id")
    webhooks.queue(user["id"], invoice_id, webhooks.for_account(event))   # sent by the queue loop
    return {"forwarded": True}


# ---------------------------------------------------------------- admin: accounts

@app.get("/admin/users")
def admin_users(_admin: dict = Depends(require_admin)):
    return [db.public_user(u) for u in db.list_users()]


@app.post("/admin/users")
def admin_create_user(body: dict = Body(...), _admin: dict = Depends(require_admin)):
    email = (_clean(body.get("email")) or "").lower()
    password = str(body.get("password") or "")
    if not EMAIL_RE.match(email) or len(password) < 8:
        raise HTTPException(422, "E-mail invalide ou mot de passe trop court (8 caractères minimum)")
    if db.get_user_by_email(email):
        raise HTTPException(409, "Un compte existe déjà avec cette adresse")
    plan = body.get("plan") or config.DEFAULT_PLAN
    if plan not in plans.PLANS:
        raise HTTPException(422, "Formule invalide")
    user = db.create_user(email, password, plan=plan, is_admin=bool(body.get("is_admin")),
                          first_name=_clean(body.get("first_name"), 80), last_name=_clean(body.get("last_name"), 80),
                          company=_clean(body.get("company")))
    return db.public_user(user)


@app.put("/admin/users/{user_id}")
def admin_update_user(user_id: int, body: dict = Body(...), admin: dict = Depends(require_admin)):
    if not db.get_user(user_id):
        raise HTTPException(404, "Compte introuvable")
    if user_id == admin["id"] and body.get("is_admin") is False:
        raise HTTPException(422, "Vous ne pouvez pas retirer vos propres droits d'administrateur")
    fields = {k: body[k] for k in ("plan", "is_admin", "invoices_used") if k in body}
    try:
        return db.public_user(db.update_user(user_id, **fields))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@app.delete("/admin/users/{user_id}")
def admin_delete_user(user_id: int, admin: dict = Depends(require_admin)):
    if user_id == admin["id"]:
        raise HTTPException(422, "Vous ne pouvez pas supprimer votre propre compte")
    db.delete_user(user_id)
    return {"deleted": user_id}


# ---------------------------------------------------------------- engine proxy

def owner_id(user: dict) -> str:
    return f"user-{user['id']}"


async def forward(request: Request, path: str, user: dict, *, scoped: bool = True,
                  body: bytes | None = None, headers: dict | None = None) -> Response:
    h = {"X-Forwarded-User": user["email"]}
    if scoped:
        h["X-Owner"] = owner_id(user)
    if ct := request.headers.get("content-type"):
        h["Content-Type"] = ct
    h.update(headers or {})
    try:
        r = await client.request(request.method, f"/api/{path}", params=request.query_params,
                                 content=body if body is not None else await request.body(), headers=h)
    except httpx.HTTPError as e:
        log.warning("engine unreachable: %s", e)
        raise HTTPException(502, "Le moteur d'extraction est injoignable. Réessayez dans un instant.") from e
    keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "cache-control", "content-disposition")}
    return Response(r.content, status_code=r.status_code, headers=keep)


async def submit(user: dict, files: list, params, reviewer: str) -> JSONResponse:
    """Count the files, take them from the allowance, forward, then give back what wasn't accepted.
    Shared by the app (session) and the public API (/v1, token)."""
    if not files:
        raise HTTPException(422, "Aucun fichier reçu")
    if len(files) > config.MAX_UPLOAD_FILES:
        raise HTTPException(422, f"{config.MAX_UPLOAD_FILES} fichiers maximum par envoi")
    ok, fresh = db.reserve(user["id"], len(files))
    if not ok:
        usage = db.public_user(fresh)["usage"]
        left = usage["remaining"] or 0
        msg = (f"Il vous reste {left} facture{'s' if left > 1 else ''} sur votre formule {usage['plan_label']}."
               if left else f"Vous avez utilisé toutes les factures de votre formule {usage['plan_label']}.")
        return JSONResponse({"detail": msg, "code": "quota_exceeded", "usage": usage}, status_code=402)
    multipart = [("files", (f.filename or "upload", await f.read(), f.content_type or "application/octet-stream"))
                 for f in files]
    h = {"X-Owner": owner_id(user), "X-Forwarded-User": reviewer,
         "X-Review-Policy": "always" if fresh["review_required"] else "never"}
    try:
        r = await client.post("/api/extract", params=params, files=multipart, headers=h)
    except httpx.HTTPError as e:
        db.release(user["id"], len(files))
        raise HTTPException(502, "Le moteur d'extraction est injoignable. Réessayez dans un instant.") from e
    if r.status_code >= 400:
        db.release(user["id"], len(files))
        return Response(r.content, status_code=r.status_code, media_type="application/json")
    results = r.json()
    # Not counted: files the engine refused (no id) and ones it stored but couldn't queue (status error).
    db.release(user["id"], sum(1 for x in results if not x.get("id") or x.get("status") == "error"))
    return JSONResponse(results, status_code=r.status_code)


def _form_files(form) -> list:
    return [f for key, f in form.multi_items() if key in ("files", "file") and hasattr(f, "read")]


@app.post("/api/extract")
async def extract(request: Request, user: dict = Depends(require_user)):
    form = await request.form()
    return await submit(user, _form_files(form), request.query_params, user["email"])


_USER_ROUTES = [
    ("GET", re.compile(r"invoices")), ("GET", re.compile(r"counts")), ("GET", re.compile(r"schema")),
    ("GET", re.compile(r"invoices/\d+")), ("PUT", re.compile(r"invoices/\d+")), ("DELETE", re.compile(r"invoices/\d+")),
    ("GET", re.compile(r"invoices/\d+/image")), ("GET", re.compile(r"invoices/\d+/page/\d+")),
    ("POST", re.compile(r"invoices/\d+/(approve|reextract)")),
]
# Engine-wide tools: models, OCR, queue, corrections dataset.
_ADMIN_ROUTES = [("GET", re.compile(r"settings")), ("PUT", re.compile(r"settings")),
                 ("GET", re.compile(r"queue")), ("GET", re.compile(r"corrections"))]


def _with_webhook(user: dict, rows: list[dict]) -> list[dict]:
    """Adds each invoice's webhook delivery (None when never sent) for the history."""
    found = db.deliveries_for(user["id"], [r["id"] for r in rows if isinstance(r.get("id"), int)])
    for r in rows:
        r["webhook"] = found.get(r.get("id"))
    return rows


@app.get("/api/invoices")
async def list_invoices(request: Request, user: dict = Depends(require_user)):
    r = await forward(request, "invoices", user)
    if r.status_code != 200:
        return r
    rows = json.loads(r.body)
    return JSONResponse(_with_webhook(user, rows) if isinstance(rows, list) else rows)


@app.get("/api/invoices/{invoice_id}")
async def get_invoice(invoice_id: int, request: Request, user: dict = Depends(require_user)):
    r = await forward(request, f"invoices/{invoice_id}", user)
    if r.status_code != 200:
        return r
    return JSONResponse(_with_webhook(user, [json.loads(r.body)])[0])


@app.post("/api/invoices/{invoice_id}/webhook")
async def resend_webhook(invoice_id: int, user: dict = Depends(require_user)):
    """Manual send from the history: today's invoice data, one attempt, result returned."""
    if not user.get("webhook_url"):
        raise HTTPException(422, "Configurez d'abord une URL de webhook (onglet Compte)")
    current = db.get_delivery(user["id"], invoice_id)
    if current and current["status"] == "sent":
        raise HTTPException(409, "Cette facture a déjà été envoyée avec succès")
    try:
        r = await client.get(f"/api/invoices/{invoice_id}",
                             headers={"X-Owner": owner_id(user), "X-Forwarded-User": user["email"]})
    except httpx.HTTPError as e:
        raise HTTPException(502, "Le moteur d'extraction est injoignable. Réessayez dans un instant.") from e
    if r.status_code == 404:
        raise HTTPException(404, "Facture introuvable")
    r.raise_for_status()
    inv = r.json()
    if inv.get("status") != "validated":
        raise HTTPException(422, "Seules les factures validées sont envoyées")
    webhooks.queue(user["id"], invoice_id, webhooks.event_from_invoice(inv))
    row = db.get_delivery(user["id"], invoice_id)
    delivery = await webhooks.attempt(row, retry=False)
    return db._delivery_out(delivery)


@app.api_route("/api/{path:path}", methods=["GET", "PUT", "POST", "DELETE"])
async def api_proxy(path: str, request: Request, user: dict = Depends(require_user)):
    m = request.method
    if any(m == meth and rx.fullmatch(path) for meth, rx in _USER_ROUTES):
        return await forward(request, path, user)
    if any(m == meth and rx.fullmatch(path) for meth, rx in _ADMIN_ROUTES):
        if not user["is_admin"]:
            raise HTTPException(403, "Réservé aux administrateurs")
        return await forward(request, path, user, scoped=False)
    raise HTTPException(404, "Not found")


# ---------------------------------------------------------------- public API (/v1, token)
# For ERPs and scripts: `Authorization: Bearer pl_..._...` (or `X-API-Key`), one token per API client,
# created in Compte › API. No cookies, so no CSRF guard. Documented in static/docs*.html (#api).

PENDING = {"queued", "processing"}
_SUMMARY = ("id", "filename", "status", "stage", "error", "created_at", "updated_at", "page_count", "confidence",
            "invoice_number", "invoice_date", "vendor_name", "total", "currency", "edited", "reviewed_at",
            "reviewed_by")


def _v1_error(status: int, detail: str, code: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code}, status_code=status,
                        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)


class _ApiAuthError(Exception):
    pass


@app.exception_handler(_ApiAuthError)
async def _api_auth_error(_request: Request, _exc: _ApiAuthError):
    return _v1_error(401, "Invalid or missing API token", "unauthorized")


def require_api_client(request: Request) -> dict:
    """The account behind the token, with `_client` (the API client) and `_reviewer` (for the audit trail)."""
    token = request.headers.get("x-api-key", "").strip()
    auth = request.headers.get("authorization", "")
    if not token and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    found = db.api_client_user(token)
    if not found:
        raise _ApiAuthError()
    user, api_client = found
    return {**user, "_client": api_client, "_reviewer": f"{user['email']} (API: {api_client['name']})"}


def _summary(inv: dict) -> dict:
    out = {k: inv.get(k) for k in _SUMMARY}
    v = inv.get("validation") or {}
    out["validation"] = {k: v.get(k) for k in ("status", "confidence", "errors", "warnings", "issues")
                         if k in v} if v else None   # errors/warnings are counts, issues the details
    out["links"] = {"self": f"/v1/invoices/{inv['id']}", "data": f"/v1/invoices/{inv['id']}/data",
                    "validate": f"/v1/invoices/{inv['id']}/validate"}
    return out


async def _engine(method: str, path: str, user: dict, **kw) -> httpx.Response:
    h = {"X-Owner": owner_id(user), "X-Forwarded-User": user["_reviewer"]}
    try:
        return await client.request(method, f"/api/{path}", headers=h, **kw)
    except httpx.HTTPError as e:
        log.warning("engine unreachable: %s", e)
        raise HTTPException(502, "Extraction engine unreachable, retry shortly") from e


async def _engine_invoice(invoice_id: int, user: dict) -> dict:
    r = await _engine("GET", f"invoices/{invoice_id}", user)
    if r.status_code == 404:
        raise HTTPException(404, "Invoice not found")
    r.raise_for_status()
    return r.json()


@app.get("/v1/usage")
def v1_usage(user: dict = Depends(require_api_client)):
    """Plan and invoices left, plus the client the token belongs to."""
    return {"client": user["_client"], **db.public_user(user)["usage"]}


@app.post("/v1/invoices", status_code=202)
async def v1_submit(request: Request, user: dict = Depends(require_api_client)):
    """multipart/form-data, one or more `file` / `files` parts (PDF, JPEG, PNG, 25 MB each)."""
    form = await request.form()
    r = await submit(user, _form_files(form), request.query_params, user["_reviewer"])
    if r.status_code != 202:
        return r
    rows = json.loads(r.body)
    return JSONResponse([_summary(x) if isinstance(x.get("id"), int) else x for x in rows],
                        status_code=202)


@app.get("/v1/invoices")
async def v1_list(status: str | None = None, q: str | None = None, limit: int = 50, offset: int = 0,
                  user: dict = Depends(require_api_client)):
    params = {"limit": max(1, min(limit, 200)), "offset": max(0, offset)}
    if status:
        params["status"] = status
    if q:
        params["q"] = q
    r = await _engine("GET", "invoices", user, params=params)
    r.raise_for_status()
    return [_summary(x) for x in r.json()]


@app.get("/v1/invoices/{invoice_id}")
async def v1_invoice(invoice_id: int, user: dict = Depends(require_api_client)):
    """Processing status, checks and key fields of one invoice."""
    return _summary(await _engine_invoice(invoice_id, user))


@app.get("/v1/invoices/{invoice_id}/data")
async def v1_invoice_data(invoice_id: int, user: dict = Depends(require_api_client)):
    """The extracted invoice JSON (with human corrections) and the full check report."""
    inv = await _engine_invoice(invoice_id, user)
    if inv["status"] in PENDING:
        return JSONResponse({"detail": "Extraction still running", "code": "not_ready", "status": inv["status"]},
                            status_code=409, headers={"Retry-After": "5"})
    if inv["status"] == "error":
        return JSONResponse({"detail": inv.get("error") or "Extraction failed", "code": "extraction_failed",
                             "status": "error"}, status_code=422)
    return {"id": inv["id"], "status": inv["status"], "confidence": inv.get("confidence"),
            "data": inv.get("data"), "validation": inv.get("validation")}


@app.post("/v1/invoices/{invoice_id}/validate")
async def v1_validate(invoice_id: int, body: dict | None = Body(None), user: dict = Depends(require_api_client)):
    """Optional {"data": {...corrected invoice...}, "approve": true}. Corrections are saved and checked
    again; with approve (default) the invoice is then marked validated, which sends the webhook."""
    body = body or {}
    data = body.get("data")
    if data is not None and not isinstance(data, dict):
        raise HTTPException(422, "`data` must be the invoice JSON object")
    inv = await _engine_invoice(invoice_id, user)
    if inv["status"] in PENDING:
        return JSONResponse({"detail": "Extraction still running", "code": "not_ready", "status": inv["status"]},
                            status_code=409, headers={"Retry-After": "5"})
    if data is not None:
        r = await _engine("PUT", f"invoices/{invoice_id}", user, json={"data": data})
        if r.status_code >= 400:
            return Response(r.content, status_code=r.status_code, media_type="application/json")
        inv = r.json()
    if body.get("approve", True) and inv["status"] != "validated":
        r = await _engine("POST", f"invoices/{invoice_id}/approve", user)
        if r.status_code == 409:
            return JSONResponse({"detail": "Nothing to validate: the extraction produced no data",
                                 "code": "no_data"}, status_code=409)
        r.raise_for_status()
        inv = r.json()
    return {**_summary(inv), "data": inv.get("data"), "validation": inv.get("validation")}


# ---------------------------------------------------------------- pages

_ASSET = re.compile(r"""(["'])(/static/[^"'?#]+\.(?:js|css))\1""")


def _versioned(m: re.Match) -> str:
    """/static/js/app.js -> /static/js/app.js?v=<mtime>: a new URL on each deploy, so CDN or browser
    caches (Cloudflare ignores no-cache on .js/.css) never serve an old script with a new page."""
    f = STATIC / m.group(2).removeprefix("/static/")
    v = int(f.stat().st_mtime) if f.exists() else 0
    return f"{m.group(1)}{m.group(2)}?v={v}{m.group(1)}"


def _page(name: str) -> HTMLResponse:
    html = _ASSET.sub(_versioned, (STATIC / name).read_text(encoding="utf-8"))
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/")
def home(request: Request):
    if not config.MARKETING:
        return RedirectResponse("/app" if current_user(request) else "/connexion", 302)
    return _page("index.html")


@app.get("/inscription")
def signup_page(request: Request):
    if current_user(request):
        return RedirectResponse("/app", 302)
    return _page("inscription.html")


@app.get("/connexion")
def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/app", 302)
    return _page("connexion.html")


@app.get("/app")
def app_page(request: Request):
    if not current_user(request):
        return RedirectResponse("/connexion", 302)
    return _page("app.html")


DOCS_PAGES = {"fr": "docs.html", "en": "docs.en.html"}


@app.get("/docs")
@app.get("/docs/{lang}")
def docs_page(request: Request, lang: str | None = None):
    """Developer docs (webhook and /v1 REST API), for signed-in accounts. French by default; /docs/en in
    English. /docs follows the reader's last choice (docs_lang cookie, set by the page's FR/EN switch)."""
    if not current_user(request):
        return RedirectResponse("/connexion", 302)
    if lang is None:
        lang = request.cookies.get("docs_lang", "fr")
    if lang not in DOCS_PAGES:
        raise HTTPException(404, "Not found")
    return _page(DOCS_PAGES[lang])


@app.get("/health")
async def health():
    try:
        engine = (await client.get("/health", timeout=4)).status_code == 200
    except httpx.HTTPError:
        engine = False
    return {"ok": True, "engine": engine, "database": "postgresql" if db.PG else "sqlite"}


app.mount("/static", StaticFiles(directory=STATIC), name="static")
