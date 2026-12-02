"""Job queue in the database (PostgreSQL, or SQLite for local runs): no broker to run.

The `invoices` table is the queue: new_job() sets status='queued' with a fresh job_id; a worker
takes the oldest queued row with one atomic UPDATE (PostgreSQL: FOR UPDATE SKIP LOCKED, so any
number of workers in any number of processes never take the same row).

Crash safety: a running job refreshes `heartbeat_at` every HEARTBEAT seconds. Rows stuck in
'processing' without a heartbeat for STALE seconds (worker killed, machine rebooted) go back to
'queued'; after MAX_ATTEMPTS they become 'error' instead of looping forever.
"""
import logging
import threading

from . import db

log = logging.getLogger("invoice.queue")

HEARTBEAT = 10
STALE = 60
MAX_ATTEMPTS = 3

_wake = threading.Event()   # wakes this process's idle workers at once after an upload


def enqueue(jobs: dict[int, str]) -> dict[int, str | None]:
    """The rows are already queued by db.new_job(); just wake local workers. Returns {id: error|None}."""
    if jobs:
        _wake.set()
    return {iid: None for iid in jobs}


def wait(timeout: float) -> None:
    """Idle worker: sleep until an upload in this process or the timeout (other processes poll)."""
    if _wake.wait(timeout):
        _wake.clear()


def dequeue() -> tuple[int, str | None] | None:
    return db.take_next_job()


def heartbeat(invoice_id: int, job_id: str | None) -> None:
    db.job_heartbeat(invoice_id, job_id)


def requeue_stale() -> None:
    requeued, failed = db.requeue_stale_jobs(STALE, MAX_ATTEMPTS)
    if requeued or failed:
        log.warning("stale jobs: %d re-queued, %d failed after %d attempts", requeued, failed, MAX_ATTEMPTS)


def health() -> dict:
    try:
        counts = db.status_counts()
        return {"ok": True, "backend": "postgresql" if db.PG else "sqlite",
                "queued": counts.get("queued", 0), "processing": counts.get("processing", 0)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
