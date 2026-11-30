"""Per-account webhooks: the engine's invoice.validated events, re-signed and sent to each account's URL.

The engine POSTs every event to /internal/engine-events (signed with ENGINE_WEBHOOK_SECRET). The
event names the invoice's owner (`user-<id>`); that account's webhook_url receives:
  headers  X-Facturo-Event: invoice.validated
           X-Facturo-Delivery: <uuid>
           X-Facturo-Timestamp: <unix seconds>
           X-Facturo-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>", key = the account's secret>
           + the account's authentication, if any (webhook_auth): Authorization: Bearer <token> |
             Authorization: Basic ... | <custom header>: <value> | Authorization: Bearer <OAuth2 token>
  body     {"event": "invoice.validated", "sent_at": ..., "invoice": {...}}   (no owner field)
Receivers should recompute the signature and reject timestamps older than ~5 minutes (replays).

Deliveries are rows in accounts_webhook_deliveries, sent by a background loop (run_queue), so
scheduled retries survive a restart. A 2xx answer (204 without a body included) = sent. An error
answer, a timeout or a connection failure is retried RETRY_SCHEDULE later (10 s, 1 min, 2 min, 5 min,
10 min); after the last one the delivery is `error`, and the user can resend it from the history.

Webhook URLs must be http(s) and resolve to public addresses only, so an account can't make the
server call internal services (the engine, the database, the cloud metadata endpoint...).
ALLOW_PRIVATE_WEBHOOKS=true lifts that for on-premise installs posting to their own LAN.
"""
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import re
import socket
import time
import uuid
from datetime import timedelta
from urllib.parse import urlsplit

import httpx

from . import config, db

log = logging.getLogger("webhooks")
RETRY_SCHEDULE = (10, 60, 120, 300, 600)      # seconds after each failed attempt
POLL_SECONDS = 2
TIMEOUT = 10
client = httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, headers={"User-Agent": "Facturo-Webhook/1.0"})


class WebhookError(ValueError):
    pass


def new_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(24)


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def _addresses(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [i[4][0] for i in infos]


async def check_url(url: str) -> str:
    """The URL, cleaned, or WebhookError with a message for the user."""
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise WebhookError("L'URL doit commencer par https:// (ou http://)")
    if len(url) > 2000:
        raise WebhookError("URL trop longue")
    if config.ALLOW_PRIVATE_WEBHOOKS:
        return url
    try:
        addrs = await _addresses(parts.hostname)
    except OSError as e:
        raise WebhookError(f"Hôte introuvable : {parts.hostname}") from e
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise WebhookError("Cette adresse pointe vers un réseau privé : utilisez une URL publique")
    return url


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    """Account webhooks: the signature covers the timestamp too, so a captured request can't be replayed later."""
    return sign(secret, f"{timestamp}.".encode() + body)


# ---------------------------------------------------------------- receiver authentication

AUTH_TYPES = ("none", "bearer", "basic", "header", "oauth2")
_AUTH_FIELDS = {
    "none": (),
    "bearer": ("token",),
    "basic": ("username", "password"),
    "header": ("header_name", "header_value"),
    "oauth2": ("token_url", "client_id", "client_secret", "scope", "client_auth"),
}
SECRET_FIELDS = {"token", "password", "header_value", "client_secret"}
MASK = "••••••••"
_RESERVED = {"host", "content-type", "content-length", "transfer-encoding", "connection", "user-agent"}
_oauth_tokens: dict[int, tuple[str, float]] = {}   # account id -> (access token, expiry, epoch seconds)


def load_auth(user: dict) -> dict:
    try:
        auth = json.loads(user.get("webhook_auth") or "{}")
    except ValueError:
        auth = {}
    return auth if auth.get("type") in AUTH_TYPES else {"type": "none"}


def public_auth(auth: dict) -> dict:
    """For the browser: secrets replaced by MASK (or "" when unset)."""
    return {k: (MASK if v else "") if k in SECRET_FIELDS else v for k, v in auth.items()}


async def clean_auth(new: dict, old: dict) -> dict:
    """Validated settings. A secret left as MASK keeps the stored one."""
    kind = (new or {}).get("type") or "none"
    if kind not in AUTH_TYPES:
        raise WebhookError("Type d'authentification inconnu")
    out = {"type": kind}
    keep = old if old.get("type") == kind else {}
    for f in _AUTH_FIELDS[kind]:
        v = str(new.get(f) or "").strip()
        if f in SECRET_FIELDS and v == MASK:
            v = keep.get(f, "")
        out[f] = v[:4000]
    if kind == "bearer" and not out["token"]:
        raise WebhookError("Indiquez le jeton (token)")
    if kind == "basic" and not (out["username"] and out["password"]):
        raise WebhookError("Indiquez l'utilisateur et le mot de passe")
    if kind == "header":
        name = out["header_name"]
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", name):
            raise WebhookError("Nom d'en-tête invalide (lettres, chiffres et tirets)")
        if name.lower() in _RESERVED or name.lower().startswith("x-facturo-"):
            raise WebhookError(f"L'en-tête {name} est réservé")
        if not out["header_value"]:
            raise WebhookError("Indiquez la valeur de l'en-tête")
        if any(ch in out["header_value"] for ch in "\r\n"):
            raise WebhookError("La valeur de l'en-tête ne peut pas contenir de retour à la ligne")
    if kind == "oauth2":
        if not (out["token_url"] and out["client_id"] and out["client_secret"]):
            raise WebhookError("Indiquez l'URL du jeton, le client_id et le client_secret")
        out["token_url"] = await check_url(out["token_url"])
        out["client_auth"] = out["client_auth"] if out["client_auth"] in ("basic", "body") else "basic"
    return out


def forget_token(user_id: int) -> None:
    _oauth_tokens.pop(user_id, None)


async def _oauth_token(user_id: int, auth: dict) -> str:
    cached = _oauth_tokens.get(user_id)
    if cached and cached[1] > time.time():
        return cached[0]
    url = await check_url(auth["token_url"])
    data = {"grant_type": "client_credentials"}
    if auth.get("scope"):
        data["scope"] = auth["scope"]
    kwargs = {}
    if auth.get("client_auth") == "body":
        data.update(client_id=auth["client_id"], client_secret=auth["client_secret"])
    else:
        kwargs["auth"] = (auth["client_id"], auth["client_secret"])
    try:
        r = await client.post(url, data=data, headers={"Accept": "application/json"}, **kwargs)
    except httpx.HTTPError as e:
        raise WebhookError(f"OAuth2 : serveur de jetons injoignable ({e.__class__.__name__})") from e
    if r.status_code >= 300:
        raise WebhookError(f"OAuth2 : le serveur de jetons a répondu HTTP {r.status_code}")
    try:
        body = r.json()
        token = body["access_token"]
    except (ValueError, KeyError, TypeError) as e:
        raise WebhookError("OAuth2 : réponse sans access_token") from e
    ttl = float(body.get("expires_in") or 3600)
    _oauth_tokens[user_id] = (token, time.time() + max(30.0, ttl - 30))
    return token


async def auth_headers(user_id: int, auth: dict) -> dict:
    kind = auth.get("type")
    if kind == "bearer":
        return {"Authorization": f"Bearer {auth['token']}"}
    if kind == "basic":
        pair = f"{auth['username']}:{auth['password']}".encode()
        return {"Authorization": "Basic " + base64.b64encode(pair).decode()}
    if kind == "header":
        return {auth["header_name"]: auth["header_value"]}
    if kind == "oauth2":
        return {"Authorization": f"Bearer {await _oauth_token(user_id, auth)}"}
    return {}


async def send(user: dict, event: dict | str) -> str | None:
    """One delivery attempt to the account's URL. None when the receiver answered 2xx, else the error."""
    try:
        url = await check_url(user.get("webhook_url") or "")   # again at send time: DNS may have changed
        auth = load_auth(user)
        extra = await auth_headers(int(user["id"]), auth)
    except WebhookError as e:
        return str(e)
    body = (event if isinstance(event, str) else json.dumps(event, ensure_ascii=False, default=str)).encode()
    name = (json.loads(body) or {}).get("event", "")
    ts = int(time.time())
    headers = {**extra, "Content-Type": "application/json", "X-Facturo-Event": name,
               "X-Facturo-Delivery": uuid.uuid4().hex, "X-Facturo-Timestamp": str(ts),
               "X-Facturo-Signature": sign_payload(user.get("webhook_secret") or "", ts, body)}
    try:
        r = await client.post(url, content=body, headers=headers)
    except httpx.TimeoutException:
        return f"Délai dépassé ({TIMEOUT} s)"
    except httpx.HTTPError as e:
        return str(e) or e.__class__.__name__
    if r.status_code in (401, 403) and auth.get("type") == "oauth2":
        forget_token(int(user["id"]))          # fetch a fresh token on the next attempt
    return None if 200 <= r.status_code < 300 else f"HTTP {r.status_code}"


# ---------------------------------------------------------------- delivery queue

def queue(user_id: int, invoice_id: int, event: dict) -> None:
    db.queue_delivery(user_id, invoice_id, json.dumps(event, ensure_ascii=False, default=str))


async def attempt(row: dict, *, retry: bool = True) -> dict:
    """Send one queued delivery and record the outcome. retry=False (manual send): no new schedule."""
    user = db.get_user(int(row["user_id"]))
    ts = db.now()
    if not user or not user.get("webhook_url"):
        error = "Aucune URL de webhook configurée"
    else:
        error = await send(user, row["event_json"])
    attempts = int(row["attempts"]) + 1
    if error is None:
        fields = {"status": "sent", "sent_at": db.iso(ts), "last_error": None, "next_attempt_at": None}
    else:
        retries_done = attempts - 1
        if retry and user and user.get("webhook_url") and retries_done < len(RETRY_SCHEDULE):
            nxt = ts + timedelta(seconds=RETRY_SCHEDULE[retries_done])
            fields = {"status": "retrying", "last_error": error, "next_attempt_at": db.iso(nxt)}
        else:
            fields = {"status": "error", "last_error": error, "next_attempt_at": None}
        log.warning("account %s invoice %s: webhook attempt %s failed (%s)", row["user_id"], row["invoice_id"],
                    attempts, error)
    db.update_delivery(row["id"], attempts=attempts, last_attempt_at=db.iso(ts), **fields)
    if user:
        db.update_user(user["id"], webhook_last_at=db.iso(ts), webhook_last_status=error or "ok")
    return db.get_delivery(int(row["user_id"]), int(row["invoice_id"]))


async def process_due() -> int:
    rows = db.due_deliveries()
    for row in rows:
        try:
            await attempt(row)
        except Exception:  # one bad row must not stop the queue
            log.exception("webhook delivery %s failed unexpectedly", row["id"])
    return len(rows)


async def run_queue() -> None:
    """Background loop started with the app (WEBHOOK_WORKER=false turns it off)."""
    while True:
        try:
            await process_due()
        except Exception:
            log.exception("webhook queue")
        await asyncio.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- events

def for_account(engine_event: dict) -> dict:
    """The engine's event as an account receives it (tenant tag removed)."""
    event = json.loads(json.dumps(engine_event))
    (event.get("invoice") or {}).pop("owner", None)
    return event


_INVOICE_KEYS = ("id", "filename", "mime_type", "status", "confidence", "edited", "invoice_number", "invoice_date",
                 "vendor_name", "vendor_tax_id", "total", "currency", "created_at", "updated_at", "reviewed_at",
                 "reviewed_by", "review_policy", "data")


def event_from_invoice(inv: dict) -> dict:
    """invoice.validated built from the engine's invoice (manual resend: today's data)."""
    v = inv.get("validation") or {}
    out = {k: inv.get(k) for k in _INVOICE_KEYS}
    out["validation"] = {k: v.get(k) for k in ("status", "confidence", "errors", "warnings", "issues")}
    return {"event": "invoice.validated", "sent_at": db.iso(db.now()), "invoice": out}


def sample_event() -> dict:
    return {"event": "invoice.test", "sent_at": db.iso(db.now()),
            "invoice": {"id": 0, "filename": "exemple.pdf", "status": "validated", "invoice_number": "F-2026-0001",
                        "vendor_name": "Exemple SARL", "total": 1200.0, "currency": "MAD",
                        "data": {"invoice_number": "F-2026-0001", "total": 1200.0, "currency": "MAD"}}}
