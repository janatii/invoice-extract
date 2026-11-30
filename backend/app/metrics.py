"""Prometheus metrics: served at /metrics by the web app (and by standalone workers on WORKER_METRICS_PORT)."""
import time

from prometheus_client import Counter, Histogram

JOBS = Counter("invoice_jobs_total", "Finished extraction jobs by outcome", ["status"])
JOB_SECONDS = Histogram("invoice_job_seconds", "End-to-end job duration",
                        buckets=(5, 10, 20, 30, 60, 90, 120, 180, 300, 600))
STAGE_SECONDS = Histogram("invoice_stage_seconds", "Duration per pipeline stage", ["stage"],
                          buckets=(0.1, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300))
UPLOADS = Counter("invoice_uploads_total", "Uploads by result", ["result"])  # accepted | duplicate | rejected
REVIEWS = Counter("invoice_reviews_total", "Human review actions", ["action"])  # edit | approve


def stage_done(stage: str, started: float) -> None:
    STAGE_SECONDS.labels(stage).observe(time.perf_counter() - started)


def job_done(status: str, started: float) -> None:
    JOBS.labels(status).inc()
    JOB_SECONDS.observe(time.perf_counter() - started)
