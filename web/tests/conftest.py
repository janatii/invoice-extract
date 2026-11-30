"""Web tests run against a fake engine (httpx MockTransport) and a throwaway accounts database:

    pytest              # SQLite in a temp folder
    TEST_PG=1 pytest    # PostgreSQL (throwaway server from the `pgserver` package)
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = Path(tempfile.mkdtemp(prefix="facturo-web-tests-"))
os.environ["WEB_DATA_DIR"] = str(_tmp / "data")
os.environ.pop("WEB_DATABASE_URL", None)
os.environ["BACKEND_API_KEY"] = "engine-key"
os.environ["WEBHOOK_WORKER"] = "false"   # tests run the queue by hand (webhooks.process_due)
_pg = None
if os.getenv("TEST_PG"):
    import pgserver  # noqa: E402

    _pg = pgserver.get_server(str(_tmp / "pg"), cleanup_mode="stop")
    _pg.psql("CREATE DATABASE web_test;")
    os.environ["WEB_DATABASE_URL"] = _pg.get_uri().rsplit("/", 1)[0] + "/web_test"

import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *a, **k: False


def pytest_sessionfinish(session, exitstatus):
    if _pg is not None:
        _pg.cleanup()
