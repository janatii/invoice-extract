"""SQLite storage (stdlib sqlite3; swap for SQLAlchemy/Postgres later if needed)."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR") or Path(__file__).resolve().parent.parent / "data")
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "invoices.db"

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    filename        TEXT NOT NULL,
    image_path      TEXT NOT NULL,
    mime_type       TEXT NOT NULL,
    status          TEXT NOT NULL,          -- queued | processing | ok | error
    error           TEXT,
    provider        TEXT,
    model           TEXT,
    duration_ms     INTEGER,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    edited          INTEGER NOT NULL DEFAULT 0,
    data_json       TEXT,                   -- extracted invoice JSON
    raw_output      TEXT,                   -- model output (debugging)
    pages_json      TEXT,                   -- per-page routing: [{"page":1,"kind":"digital"}, ...]
    -- denormalized for listing / search
    vendor_name     TEXT,
    invoice_number  TEXT,
    invoice_date    TEXT,
    total           REAL,
    currency        TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoices_created ON invoices(created_at DESC);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init() -> None:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")  # web app + worker processes write concurrently
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(invoices)")}
        if "pages_json" not in cols:  # migrate older databases
            c.execute("ALTER TABLE invoices ADD COLUMN pages_json TEXT")


@contextmanager
def conn():
    with _lock:
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def _summary_fields(data: dict | None) -> dict:
    data = data or {}
    vendor = data.get("vendor") or {}
    total = data.get("total")
    return {
        "vendor_name": vendor.get("name") if isinstance(vendor, dict) else None,
        "invoice_number": data.get("invoice_number"),
        "invoice_date": data.get("invoice_date"),
        "total": total if isinstance(total, (int, float)) else None,
        "currency": data.get("currency"),
    }


def row_to_dict(r: sqlite3.Row, full: bool = True) -> dict:
    d = dict(r)
    d["data"] = json.loads(d.pop("data_json")) if d.get("data_json") else None
    d["pages"] = json.loads(d.pop("pages_json")) if d.get("pages_json") else None
    if not full:
        d.pop("data", None)
        d.pop("raw_output", None)
    d["edited"] = bool(d["edited"])
    return d


def insert_invoice(filename: str, image_path: str, mime_type: str) -> int:
    ts = now()
    with conn() as c:
        cur = c.execute(
            "INSERT INTO invoices (created_at, updated_at, filename, image_path, mime_type, status) "
            "VALUES (?, ?, ?, ?, ?, 'queued')",
            (ts, ts, filename, image_path, mime_type),
        )
        return cur.lastrowid


def save_result(invoice_id: int, *, status: str, data: dict | None, error: str | None,
                provider: str, model: str, duration_ms: int, raw_output: str | None,
                input_tokens: int | None, output_tokens: int | None, pages: list | None = None) -> None:
    if status == "error":
        # Keep any previously extracted / hand-edited data; just record the failure.
        with conn() as c:
            c.execute(
                "UPDATE invoices SET updated_at=?, status=CASE WHEN data_json IS NULL THEN 'error' ELSE 'ok' END, "
                "error=?, provider=COALESCE(?, provider), model=COALESCE(?, model), duration_ms=?, raw_output=? WHERE id=?",
                (now(), error, provider, model, duration_ms, raw_output, invoice_id),
            )
        return
    s = _summary_fields(data)
    with conn() as c:
        c.execute(
            """UPDATE invoices SET updated_at=?, status=?, error=?, provider=?, model=?, duration_ms=?,
               input_tokens=?, output_tokens=?, edited=0, data_json=?, raw_output=?, pages_json=?,
               vendor_name=?, invoice_number=?, invoice_date=?, total=?, currency=? WHERE id=?""",
            (now(), status, error, provider, model, duration_ms, input_tokens, output_tokens,
             json.dumps(data, ensure_ascii=False) if data is not None else None, raw_output,
             json.dumps(pages) if pages is not None else None,
             s["vendor_name"], s["invoice_number"], s["invoice_date"], s["total"], s["currency"],
             invoice_id),
        )


def update_data(invoice_id: int, data: dict) -> None:
    s = _summary_fields(data)
    with conn() as c:
        c.execute(
            """UPDATE invoices SET updated_at=?, status='ok', error=NULL, edited=1, data_json=?,
               vendor_name=?, invoice_number=?, invoice_date=?, total=?, currency=? WHERE id=?""",
            (now(), json.dumps(data, ensure_ascii=False), s["vendor_name"], s["invoice_number"],
             s["invoice_date"], s["total"], s["currency"], invoice_id),
        )


def set_status(invoice_id: int, status: str, clear_error: bool = True) -> None:
    with conn() as c:
        c.execute("UPDATE invoices SET status=?, updated_at=?" + (", error=NULL" if clear_error else "") + " WHERE id=?",
                  (status, now(), invoice_id))


def status_counts() -> dict:
    with conn() as c:
        return {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM invoices GROUP BY status")}


def get_invoice(invoice_id: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    return row_to_dict(r) if r else None


def list_invoices(q: str | None = None, limit: int = 200, offset: int = 0,
                  ids: list[int] | None = None) -> list[dict]:
    sql = "SELECT * FROM invoices"
    args: list = []
    if ids:
        sql += f" WHERE id IN ({','.join('?' * len(ids))})"
        args += ids
    elif q:
        sql += " WHERE filename LIKE ? OR vendor_name LIKE ? OR invoice_number LIKE ? OR data_json LIKE ?"
        like = f"%{q}%"
        args += [like, like, like, like]
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    with conn() as c:
        rows = c.execute(sql, args).fetchall()
    return [row_to_dict(r, full=False) for r in rows]


def delete_invoice(invoice_id: int) -> str | None:
    with conn() as c:
        r = c.execute("SELECT image_path FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if not r:
            return None
        c.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
        return r["image_path"]


def get_settings() -> dict:
    with conn() as c:
        return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM settings")}


def put_settings(values: dict) -> None:
    with conn() as c:
        c.executemany(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(k, None if v is None else str(v)) for k, v in values.items()],
        )
