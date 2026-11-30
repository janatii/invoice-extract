"""Extraction workers: Kafka consumers that each run one extraction at a time.

Runs inside the web app (EMBEDDED_WORKERS=true, the default) or standalone, also on another machine:

    python -m app.worker              # worker count from Settings / EXTRACT_WORKERS
    python -m app.worker --workers 4  # fixed count

The pool re-reads the worker count every few seconds and scales up/down, so changing it in the
Settings page takes effect without a restart.
"""
import argparse
import json
import logging
import os
import signal
import threading
import time

from confluent_kafka import Consumer, KafkaError, KafkaException

from . import config, db, kafka_queue
from .extraction import process_invoice

log = logging.getLogger("invoice.worker")
MAX_WORKERS = 32


class Worker(threading.Thread):
    def __init__(self, index: int):
        super().__init__(name=f"extract-worker-{index}", daemon=True)
        self.index = index
        self.stop_event = threading.Event()
        self.busy_with: int | None = None

    def run(self):
        cfg = config.load()
        timeout_s = int(cfg.get("request_timeout") or 300)
        consumer = Consumer({
            **kafka_queue.kafka_conf(),
            "group.id": kafka_queue.group(),
            "client.id": self.name,
            "enable.auto.commit": False,               # commit only after the job is done
            "auto.offset.reset": "earliest",
            "partition.assignment.strategy": "cooperative-sticky",
            # Crashed workers leave the group after 15 s (heartbeats run in the background, so long
            # jobs are unaffected); pick up partitions added on scale-up within 10 s.
            "session.timeout.ms": 15000,
            "heartbeat.interval.ms": 3000,
            "topic.metadata.refresh.interval.ms": 10000,
            # A job may take up to request_timeout; give the consumer room before Kafka evicts it.
            "max.poll.interval.ms": max(300_000, (timeout_s + 120) * 1000),
        })
        consumer.subscribe([kafka_queue.topic()])
        log.info("%s started", self.name)
        try:
            while not self.stop_event.is_set():
                msg = consumer.poll(1.0)
                if msg is None:
                    continue
                if msg.error():
                    if msg.error().code() != KafkaError._PARTITION_EOF:
                        log.warning("%s: %s", self.name, msg.error())
                    continue
                try:
                    job = json.loads(msg.value())
                    self.busy_with = int(job["invoice_id"])
                    log.info("%s: invoice %s (partition %d, offset %d)", self.name, self.busy_with,
                             msg.partition(), msg.offset())
                    process_invoice(self.busy_with, job.get("job_id"))
                except Exception:
                    log.exception("%s: job failed: %r", self.name, msg.value())
                finally:
                    self.busy_with = None
                try:
                    consumer.commit(message=msg, asynchronous=False)
                except KafkaException as e:
                    # Partition was reassigned mid-job; the new owner will redo it (jobs are idempotent).
                    log.warning("%s: commit failed: %s", self.name, e)
        finally:
            consumer.close()
            log.info("%s stopped", self.name)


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
                n = self.desired()
                kafka_queue.ensure_topic(n)
                self.resize(n)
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
        # Workers still mid-job are daemon threads; their uncommitted jobs get redelivered.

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
