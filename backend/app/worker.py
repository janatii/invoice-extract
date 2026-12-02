"""Extraction workers: threads that take jobs from the database queue (app/jobqueue.py), one at a time.

Runs inside the web app (EMBEDDED_WORKERS=true, the default) or standalone, also on another machine
pointed at the same PostgreSQL:

    python -m app.worker              # worker count from Settings / EXTRACT_WORKERS
    python -m app.worker --workers 4  # fixed count

The pool re-reads the worker count every few seconds and scales up/down, so changing it in the
Settings page takes effect without a restart. EXTRACT_WORKERS is per process: with standalone
workers the total is the sum over processes.
"""
import argparse
import logging
import os
import signal
import threading
import time

from . import config, db, jobqueue
from .extraction import process_invoice

log = logging.getLogger("invoice.worker")
MAX_WORKERS = 32
IDLE_POLL = 2.0   # seconds between queue checks when idle (uploads in this process wake workers at once)


class Worker(threading.Thread):
    def __init__(self, index: int):
        super().__init__(name=f"extract-worker-{index}", daemon=True)
        self.index = index
        self.stop_event = threading.Event()
        self.busy_with: int | None = None

    def run(self):
        log.info("%s started", self.name)
        while not self.stop_event.is_set():
            try:
                job = jobqueue.dequeue()
            except Exception as e:  # database down: wait and retry
                log.warning("%s: queue unavailable: %s", self.name, e)
                self.stop_event.wait(5)
                continue
            if job is None:
                jobqueue.wait(IDLE_POLL)
                continue
            invoice_id, job_id = job
            self.busy_with = invoice_id
            beat_stop = threading.Event()
            beat = threading.Thread(target=self._beat, args=(invoice_id, job_id, beat_stop), daemon=True)
            beat.start()
            try:
                log.info("%s: invoice %s", self.name, invoice_id)
                process_invoice(invoice_id, job_id, claimed=True)
            except Exception:
                log.exception("%s: invoice %s failed", self.name, invoice_id)
            finally:
                beat_stop.set()
                self.busy_with = None
        log.info("%s stopped", self.name)

    @staticmethod
    def _beat(invoice_id: int, job_id: str | None, stop: threading.Event):
        while not stop.wait(jobqueue.HEARTBEAT):
            try:
                jobqueue.heartbeat(invoice_id, job_id)
            except Exception as e:
                log.warning("heartbeat for invoice %s failed: %s", invoice_id, e)


class WorkerPool:
    def __init__(self, fixed_count: int | None = None):
        self.fixed_count = fixed_count
        self.workers: list[Worker] = []
        self.stop_event = threading.Event()
        self._next_index = 0
        self._supervisor = threading.Thread(target=self._supervise, name="extract-supervisor", daemon=True)
        self.last_error: str | None = None

    def desired(self) -> int:
        n = self.fixed_count or int(config.load().get("workers") or 1)
        return max(1, min(MAX_WORKERS, n))

    def start(self):
        self._supervisor.start()

    def _supervise(self):
        while not self.stop_event.is_set():
            try:
                self.resize(self.desired())
                jobqueue.requeue_stale()
                self.last_error = None
            except Exception as e:
                if self.last_error != str(e):
                    log.error("worker pool: %s (retrying)", e)
                self.last_error = str(e)
            self.stop_event.wait(5)

    def resize(self, n: int):
        self.workers = [w for w in self.workers if w.is_alive()]
        while len(self.workers) < n:
            w = Worker(self._next_index)
            self._next_index += 1
            w.start()
            self.workers.append(w)
        # Scale down: stop the newest; each finishes its current job first.
        while len(self.workers) > n:
            self.workers.pop().stop_event.set()

    def stop(self, timeout: float = 5.0):
        self.stop_event.set()
        for w in self.workers:
            w.stop_event.set()
        deadline = time.monotonic() + timeout
        for w in self.workers:
            w.join(max(0.0, deadline - time.monotonic()))
        # Workers still mid-job are daemon threads; their rows stop getting heartbeats and are re-queued.

    def status(self) -> dict:
        alive = [w for w in self.workers if w.is_alive()]
        return {"running": len(alive), "busy": sum(1 for w in alive if w.busy_with is not None),
                "busy_with": [w.busy_with for w in alive if w.busy_with is not None],
                "error": self.last_error}


def main():
    ap = argparse.ArgumentParser(description="Invoice extraction workers")
    ap.add_argument("--workers", type=int, help="fixed worker count (default: from settings)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init()
    port = int(os.getenv("WORKER_METRICS_PORT") or 0)
    if port:
        from prometheus_client import start_http_server
        start_http_server(port)
    pool = WorkerPool(args.workers)
    pool.start()
    done = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: done.set())
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    while not done.wait(1):
        pass
    log.info("stopping...")
    pool.stop()


if __name__ == "__main__":
    main()
