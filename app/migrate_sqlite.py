"""Copy an existing SQLite database (invoices, corrections, settings) into PostgreSQL.

    DATABASE_URL=postgresql://invoice:...@localhost:5432/invoices python -m app.migrate_sqlite data/invoices.db

In Docker on the rpi5 (after copying the old data/ folder next to compose.yaml):
    docker compose run --rm app python -m app.migrate_sqlite /data/invoices.db

Ids are kept, so the uploaded files in data/uploads stay linked. UI settings are not copied unless
--with-settings (they would override .env). Refuses to run on a non-empty
target unless --force (rows with the same id are then overwritten).
"""
import argparse
import json
import sqlite3
import sys

from . import db


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("sqlite_path")
    ap.add_argument("--force", action="store_true", help="overwrite rows with the same id in a non-empty target")
    ap.add_argument("--with-settings", action="store_true",
                    help="also copy the UI settings (off by default: they override .env, and the old "
                         "machine's model/OCR addresses are usually wrong for the new one)")
    args = ap.parse_args()
    if not db.PG:
        print("DATABASE_URL must point at PostgreSQL", file=sys.stderr)
        return 2

    # Bring the old file up to the current schema first (adds the new columns).
    src = sqlite3.connect(args.sqlite_path)
    src.row_factory = sqlite3.Row
    cols = {r["name"] for r in src.execute("PRAGMA table_info(invoices)")}
    for name, typ in db._COLUMNS.items():
        if name not in cols:
            src.execute(f"ALTER TABLE invoices ADD COLUMN {name} {typ.replace('{JSON}', 'TEXT').replace('{REAL}', 'REAL')}")
    src.execute("CREATE TABLE IF NOT EXISTS corrections (id INTEGER PRIMARY KEY, invoice_id INTEGER, created_at TEXT, "
                "action TEXT, field TEXT, model_value TEXT, corrected_value TEXT, reviewer TEXT)")

    db.init()
    with db.conn() as c:
        existing = c.one("SELECT COUNT(*) AS n FROM invoices")["n"]
    if existing and not args.force:
        print(f"Target already has {existing} invoices; use --force to merge", file=sys.stderr)
        return 1

    counts = {}
    with db.conn() as c:
        for table in ("invoices", "corrections"):
            rows = [dict(r) for r in src.execute(f"SELECT * FROM {table} ORDER BY id")]
            for r in rows:
                for k in db.JSON_COLS:
                    if k in r and isinstance(r[k], str):
                        r[k] = db._j(json.loads(r[k]))
                keys = list(r)
                updates = ", ".join(f"{k}=EXCLUDED.{k}" for k in keys if k != "id")
                c.execute(f"INSERT INTO {table} ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))}) "
                          f"ON CONFLICT (id) DO UPDATE SET {updates}", [r[k] for k in keys])
            c.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                      f"GREATEST((SELECT COALESCE(MAX(id), 0) FROM {table}), 1))")
            counts[table] = len(rows)
        settings = ({r["key"]: r["value"] for r in src.execute("SELECT key, value FROM settings")}
                    if args.with_settings else {})
    if settings:
        db.put_settings(settings)
    print(f"Copied {counts['invoices']} invoices, {counts['corrections']} corrections, {len(settings)} settings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
