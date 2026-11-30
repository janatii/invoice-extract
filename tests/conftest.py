"""Test setup. The database engine is picked at import time, so run the suite once per engine:

    pytest                  # SQLite in a temp folder
    TEST_PG=1 pytest        # PostgreSQL (throwaway server from the `pgserver` package)
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

_tmp = Path(tempfile.mkdtemp(prefix="invoice-tests-"))
os.environ["DATA_DIR"] = str(_tmp / "data")
os.environ["EMBEDDED_WORKERS"] = "false"
os.environ["OCR_BACKEND"] = "none"
os.environ.pop("DATABASE_URL", None)
_pg = None
if os.getenv("TEST_PG"):
    import pgserver  # noqa: E402

    _pg = pgserver.get_server(str(_tmp / "pg"), cleanup_mode="stop")
    _pg.psql("CREATE DATABASE invoices_test;")
    os.environ["DATABASE_URL"] = _pg.get_uri().rsplit("/", 1)[0] + "/invoices_test"

# Keep .env values (Kafka address, keys...) from leaking into tests.
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False

from app import db  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def database():
    db.init()
    yield
    if _pg is not None:
        _pg.cleanup()
    shutil.rmtree(_tmp, ignore_errors=True)


@pytest.fixture
def clean_db():
    with db.conn() as c:
        c.execute("DELETE FROM invoices")
        c.execute("DELETE FROM corrections")
        c.execute("DELETE FROM settings")
    yield
