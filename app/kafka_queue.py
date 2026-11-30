"""Kafka plumbing: topic management and the job producer.

Parallelism model: one consumer group, one job at a time per consumer, and the topic has as many
partitions as the configured worker count. Kafka gives each partition to at most one consumer in a
group, so the number of partitions caps how many extractions run at once, across every worker
process. Jobs are spread round-robin over partitions.
"""
import itertools
import json
import logging
import threading
import time

from confluent_kafka import KafkaException, Producer
from confluent_kafka.admin import AdminClient, NewPartitions, NewTopic

from . import config

log = logging.getLogger("invoice.queue")


class QueueError(Exception):
    pass


_lock = threading.Lock()
_producer: Producer | None = None
_admin: AdminClient | None = None
_rr = itertools.count()


def kafka_conf() -> dict:
    cfg = config.load()
    return {"bootstrap.servers": cfg["kafka_bootstrap_servers"]}


def topic() -> str:
    return config.load()["kafka_topic"]


def group() -> str:
    return config.load()["kafka_group"]


def _get_admin() -> AdminClient:
    global _admin
    with _lock:
        if _admin is None:
            _admin = AdminClient(kafka_conf())
        return _admin


def _get_producer() -> Producer:
    global _producer
    with _lock:
        if _producer is None:
            _producer = Producer({**kafka_conf(), "acks": "all", "enable.idempotence": True,
                                  "message.timeout.ms": 15000, "client.id": "invoice-api"})
        return _producer


def partition_count(timeout: float = 5.0) -> int:
    """Partitions of the job topic (0 if it does not exist)."""
    md = _get_admin().list_topics(topic(), timeout=timeout)
    t = md.topics.get(topic())
    if t is None or t.error is not None:
        return 0
    return len(t.partitions)


def ensure_topic(min_partitions: int) -> int:
    """Create the topic, or add partitions, so it has at least `min_partitions`. Returns the count."""
    admin, name = _get_admin(), topic()
    current = partition_count()
    if current == 0:
        fut = admin.create_topics([NewTopic(name, num_partitions=min_partitions, replication_factor=1)])[name]
        try:
            fut.result(15)
            log.info("created topic %s with %d partitions", name, min_partitions)
        except KafkaException as e:
            if "TOPIC_ALREADY_EXISTS" not in str(e):
                raise
        current = partition_count()
    if current < min_partitions:
        admin.create_partitions([NewPartitions(name, min_partitions)])[name].result(15)
        log.info("topic %s: partitions %d -> %d", name, current, min_partitions)
        current = min_partitions
    return current


def _producer_partitions(producer: Producer) -> int:
    """Partition count as the producer currently sees it (also refreshes its metadata), so we never
    target a partition the producer doesn't know about yet."""
    t = producer.list_topics(topic(), timeout=5).topics.get(topic())
    n = 0 if t is None or t.error is not None else len(t.partitions)
    if n == 0:
        ensure_topic(int(config.load()["workers"]))
        t = producer.list_topics(topic(), timeout=5).topics.get(topic())
        n = 0 if t is None or t.error is not None else len(t.partitions)
    if n == 0:
        raise QueueError(f"topic {topic()} has no partitions")
    return n


def enqueue(jobs: dict[int, str]) -> dict[int, str | None]:
    """Publish one job per invoice ({invoice_id: processing id}). Returns {invoice_id: error or None}.
    Workers skip messages whose processing id no longer matches the invoice (re-queued since)."""
    invoice_ids = list(jobs)
    results: dict[int, str | None] = {}
    if not invoice_ids:
        return results
    try:
        producer = _get_producer()
        nparts = _producer_partitions(producer)
    except Exception as e:  # broker down, bad config...
        return {i: f"Queue unavailable: {e}" for i in invoice_ids}

    def on_delivery(err, msg, invoice_id):
        results[invoice_id] = None if err is None else f"Queue error: {err}"

    for iid in invoice_ids:
        payload = json.dumps({"invoice_id": iid, "job_id": jobs[iid], "queued_at": time.time()}).encode()
        try:
            producer.produce(topic(), payload, key=str(iid), partition=next(_rr) % nparts,
                             on_delivery=lambda err, msg, iid=iid: on_delivery(err, msg, iid))
        except (BufferError, KafkaException) as e:
            results[iid] = f"Queue error: {e}"
    remaining = producer.flush(20)
    for iid in invoice_ids:
        if iid not in results:
            results[iid] = "Queue error: delivery timed out" if remaining else None
    return results


def health() -> dict:
    try:
        return {"ok": True, "partitions": partition_count(timeout=2)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
