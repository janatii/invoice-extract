"""Web front end settings, all from the environment (.env).

The same image serves two deployments:
  - SaaS (default): public site, open sign-up, new accounts start on the `free` plan (10 invoices).
  - On-premise: MARKETING=false (/ goes straight to the app), SIGNUP_ENABLED=false (the first account
    becomes admin, the admin creates the others), DEFAULT_PLAN=onprem (no invoice limit).
"""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes", "on")


BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8010").rstrip("/")
BACKEND_API_KEY = os.getenv("BACKEND_API_KEY", "").strip()
BACKEND_TIMEOUT = float(os.getenv("BACKEND_TIMEOUT", "120"))

DATA_DIR = Path(os.getenv("WEB_DATA_DIR") or Path(__file__).resolve().parent.parent / "data")
DATABASE_URL = os.getenv("WEB_DATABASE_URL", "").strip()

MARKETING = _bool("MARKETING", True)
SIGNUP_ENABLED = _bool("SIGNUP_ENABLED", True)
DEFAULT_PLAN = os.getenv("DEFAULT_PLAN", "free").strip() or "free"
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}

SESSION_DAYS = int(os.getenv("SESSION_DAYS", "30"))
COOKIE_SECURE = _bool("COOKIE_SECURE", False)   # true behind HTTPS
COOKIE_NAME = "fx_session"
MAX_UPLOAD_FILES = int(os.getenv("MAX_UPLOAD_FILES", "20"))

# invoice.validated events from the engine arrive on /internal/engine-events, signed with this secret
# (compose gives the engine WEBHOOK_SECRET=$BACKEND_API_KEY). Empty: only loopback callers are accepted.
ENGINE_WEBHOOK_SECRET = os.getenv("ENGINE_WEBHOOK_SECRET", "").strip() or BACKEND_API_KEY
# Accounts may point webhooks at private/LAN addresses (on-premise only; keep false on a public SaaS).
ALLOW_PRIVATE_WEBHOOKS = _bool("ALLOW_PRIVATE_WEBHOOKS", False)
# Background loop sending queued webhook deliveries and their retries (off in tests).
WEBHOOK_WORKER = _bool("WEBHOOK_WORKER", True)
