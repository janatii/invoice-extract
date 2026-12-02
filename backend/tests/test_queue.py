"""Database job queue (app/jobqueue.py): claiming, crash recovery, a real worker thread."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app import db, extraction, jobqueue, worker


def _queued(n=1):
    ids = []
    for i in range(n):
        iid = db.insert_invoice(f"f{i}.pdf", f"uploads/f{i}.pdf", "application/pdf")
        db.new_job(iid)
        ids.append(iid)
    return ids


def _set(iid, **cols):
    with db.conn() as c:
        sets = ", ".join(f"{k}=?" for k in cols)
        c.execute(f"UPDATE invoices SET {sets} WHERE id=?", (*cols.values(), iid))


def test_take_next_job_claims_oldest_once(clean_db):
    a, b = _queued(2)
    assert db.take_next_job() == (a, db.job_id(a))
    inv = db.get_invoice(a)
    assert inv["status"] == "processing" and inv["attempts"] == 1
    assert db.take_next_job()[0] == b
    assert db.take_next_job() is None


def test_concurrent_takers_never_share_a_job(clean_db):
    ids = _queued(12)
    with ThreadPoolExecutor(6) as ex:
        got = [j for j in ex.map(lambda _: db.take_next_job(), range(20)) if j]
    assert sorted(i for i, _ in got) == sorted(ids)


def test_stale_processing_is_requeued_then_failed(clean_db):
    (iid,) = _queued()
    db.take_next_job()
    _set(iid, heartbeat_at="2000-01-01T00:00:00+00:00")
    jobqueue.requeue_stale()
    assert db.get_invoice(iid)["status"] == "queued"

    _set(iid, status="processing", attempts=jobqueue.MAX_ATTEMPTS, heartbeat_at="2000-01-01T00:00:00+00:00")
    jobqueue.requeue_stale()
    inv = db.get_invoice(iid)
    assert inv["status"] == "error" and "stopped" in inv["error"]


def test_live_heartbeat_is_not_requeued(clean_db):
    (iid,) = _queued()
    db.take_next_job()
    jobqueue.heartbeat(iid, db.job_id(iid))
    jobqueue.requeue_stale()
    assert db.get_invoice(iid)["status"] == "processing"


def test_worker_thread_processes_queue(clean_db, monkeypatch):
    done = []
    monkeypatch.setattr(worker, "process_invoice",
                        lambda iid, job, claimed=False: done.append((iid, job, claimed)))
    ids = _queued(3)
    w = worker.Worker(0)
    w.start()
    deadline = time.time() + 10
    while len(done) < 3 and time.time() < deadline:
        time.sleep(0.05)
    w.stop_event.set()
    w.join(5)
    assert [d[0] for d in done] == ids and all(d[2] for d in done)


def test_requeued_job_is_skipped_by_stale_message(clean_db, monkeypatch):
    (iid,) = _queued()
    old = db.job_id(iid)
    db.take_next_job()
    db.new_job(iid)   # user pressed "retry" meanwhile
    ran = threading.Event()
    monkeypatch.setattr(extraction, "run", lambda *a, **k: ran.set())
    monkeypatch.setattr(extraction.db, "claim", lambda *a: False)
    assert extraction.process_invoice(iid, old) is None and not ran.is_set()
