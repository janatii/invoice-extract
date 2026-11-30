"""Review policy and the `invoice.validated` event.

Review policy (per invoice, chosen by the caller at upload with `X-Review-Policy`, else the
`review_policy` setting):
  auto    the checks decide: validated when they pass, needs_review otherwise (default)
  always  every extracted invoice waits for a human approval (needs_review until approved)
  never   every extracted invoice is validated at once, whatever the checks say (issues stay visible)

Event: when an invoice becomes `validated` (checks passed, policy `never`, a reviewer's save or
Approve), the engine POSTs it to the `webhook_url` setting:
  headers  X-Event: invoice.validated · X-Signature: sha256=<hex HMAC-SHA256 of the body, key webhook_secret>
  body     {"event": "invoice.validated", "sent_at": ..., "invoice": {id, owner, filename, status, ..., data}}
Delivery runs in a background thread, 3 attempts (now, +5 s, +30 s); the outcome is kept on the
invoice (`webhook_sent_at` / `webhook_error`). Not durable across restarts.
"""
import hashlib
import hmac
import json
import logging
import threading
import time

import httpx

from . import config, db

log = logging.getLogger("webhooks")
POLICIES = ("auto", "always", "never")
RETRY_DELAYS = (0, 5, 30)


def normalize_policy(value: str | None) -> str | None:
    v = (value or "").strip().lower()
    return v if v in POLICIES else None


def apply_policy(check_status: str, policy: str | None) -> str:
    """Final invoice status from the checks' verdict (validated | needs_review) and the policy."""
    policy = normalize_policy(policy) or normalize_policy(config.load().get("review_policy")) or "auto"
    if check_status not in ("validated", "needs_review"):
        return check_status
    if policy == "always":
        return "needs_review"
    if policy == "never":
        return "validated"
    return check_status


def payload(inv: dict) -> dict:
    v = inv.get("validation") or {}
    keys = ("id", "owner", "filename", "mime_type", "status", "confidence", "edited", "invoice_number", "invoice_date",
            "vendor_name", "vendor_tax_id", "total", "currency", "created_at", "updated_at", "reviewed_at",
            "reviewed_by", "review_policy", "data")
    out = {k: inv.get(k) for k in keys}
    out["validation"] = {k: v.get(k) for k in ("status", "confidence", "errors", "warnings", "issues")}
    return {"event": "invoice.validated", "sent_at": db.now(), "invoice": out}


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post(url: str, body: bytes, headers: dict) -> httpx.Response:
    return httpx.post(url, content=body, headers=headers, timeout=10, follow_redirects=False)


def _deliver(invoice_id: int, url: str, secret: str) -> None:
    inv = db.get_invoice(invoice_id)
    if not inv or inv["status"] != "validated":
        return
    body = json.dumps(payload(inv), ensure_ascii=False, default=str).encode()
    headers = {"Content-Type": "application/json", "X-Event": "invoice.validated", "User-Agent": "invoice-extract-webhook"}
    if secret:
        headers["X-Signature"] = sign(secret, body)
    error = None
    for delay in RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            r = _post(url, body, headers)
            if r.status_code < 300:
                db.set_webhook_result(invoice_id, None)
                return
            error = f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            error = str(e) or e.__class__.__name__
        log.warning("invoice %s: webhook to %s failed (%s)", invoice_id, url, error)
    db.set_webhook_result(invoice_id, error)


def _submit(fn, *args) -> None:
    threading.Thread(target=fn, args=args, name="webhook", daemon=True).start()


def invoice_validated(invoice_id: int) -> None:
    """Send the event for an invoice that just became validated (no-op without webhook_url)."""
    cfg = config.load()
    url = (cfg.get("webhook_url") or "").strip()
    if url:
        _submit(_deliver, invoice_id, url, cfg.get("webhook_secret") or "")
