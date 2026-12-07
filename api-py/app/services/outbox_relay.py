"""
Outbox relay: publishes committed outbox rows to Kafka (Phase 4). Runs in a Celery beat
task (worker/outbox_tasks.py); synchronous, like the other Celery code.

Guarantees, and why:

  * At-least-once. A row is stamped publishedAt only after the broker acknowledged it. A
    crash between the ack and the commit re-publishes the row on the next run, so consumers
    dedupe on `eventId` (the row id). Exactly-once across Postgres and Kafka would need a
    distributed transaction; dedupe on a stable id is the standard, cheaper answer.
  * One relay at a time. Each run takes a transaction-scoped advisory lock and gives up at
    once if another run holds it. With a single publisher, and the merchant id as the
    message key, one merchant's events reach their partition in commit order. (If a send
    fails, later events in the same batch may still land first; the failed one is retried
    on the next run, so consumers should not assume strict order across a broker outage.)
  * Bounded. Batches are small and the flush has a timeout, so row locks are short.
  * Self-cleaning. Published rows older than OUTBOX_RETENTION_HOURS are deleted in small
    chunks, so the table stays the size of the backlog plus a few days.
"""
import json
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.db.models import OutboxEvent, utcnow_ms

# Any constant works; it only has to be the same in every relay process.
RELAY_LOCK_ID = 0x0E7B0C
CLEANUP_CHUNK = 1000
MAX_ERROR_LEN = 500


@dataclass(frozen=True)
class Message:
    topic: str
    key: str
    value: bytes
    headers: dict[str, str]


class Publisher(Protocol):
    def publish(self, messages: list[Message]) -> list[str | None]:
        """Send all, wait for acks. Returns one entry per message: None = acknowledged,
        else the error text. Must not raise for per-message failures."""


@dataclass
class RelayReport:
    published: int = 0
    failed: int = 0
    deleted: int = 0
    skipped_locked: bool = False
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"published": self.published, "failed": self.failed, "deleted": self.deleted,
                "skippedLocked": self.skipped_locked, "errors": self.errors[:3]}


def to_message(row: OutboxEvent) -> Message:
    value = json.dumps(row.payload, separators=(",", ":"), sort_keys=False).encode()
    return Message(topic=row.topic, key=row.key, value=value, headers={
        "event-id": row.id, "event-type": row.event_type,
        "schema-version": str(row.payload.get("version", 1)) if isinstance(row.payload, dict) else "1",
        "content-type": "application/json",
    })


def relay_once(session: Session, publisher: Publisher, *, batch_size: int = 200,
               retention: timedelta | None = timedelta(hours=72)) -> RelayReport:
    report = RelayReport()
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": RELAY_LOCK_ID}):
        session.rollback()
        report.skipped_locked = True
        return report

    rows = session.scalars(
        select(OutboxEvent).where(OutboxEvent.published_at.is_(None))
        .order_by(OutboxEvent.created_at, OutboxEvent.id).limit(batch_size).with_for_update()
    ).all()
    if rows:
        results = publisher.publish([to_message(r) for r in rows])
        now = utcnow_ms()
        for row, error in zip(rows, results, strict=True):
            if error is None:
                row.published_at = now
                report.published += 1
            else:
                row.attempts += 1
                row.last_error = error[:MAX_ERROR_LEN]
                report.failed += 1
                report.errors.append(error)

    if retention is not None:
        cutoff = utcnow_ms() - retention
        doomed = select(OutboxEvent.id).where(OutboxEvent.published_at < cutoff).limit(CLEANUP_CHUNK)
        report.deleted = session.execute(delete(OutboxEvent).where(OutboxEvent.id.in_(doomed))).rowcount or 0
    session.commit()
    return report


def backlog(session: Session) -> dict:
    """Relay lag: how many events wait, and how old the oldest is. Alert on the age."""
    count, oldest = session.execute(
        select(func.count(), func.min(OutboxEvent.created_at)).where(OutboxEvent.published_at.is_(None))
    ).one()
    age = (utcnow_ms() - oldest).total_seconds() if oldest is not None else 0.0
    return {"unpublished": int(count), "oldestAgeSeconds": round(age, 3)}


class InMemoryPublisher:
    """Test double. `fail` decides per message whether the broker 'rejects' it."""

    def __init__(self, fail=lambda message: None):
        self.sent: list[Message] = []
        self._fail = fail

    def publish(self, messages: list[Message]) -> list[str | None]:
        out = []
        for m in messages:
            err = self._fail(m)
            if err is None:
                self.sent.append(m)
            out.append(err)
        return out


class KafkaPublisher:
    """
    confluent-kafka (librdkafka) producer. Idempotent producer + acks=all: the broker
    drops librdkafka's own internal retries as duplicates, and an ack means every in-sync
    replica has the message. Created lazily per worker process (after Celery forks).
    """

    def __init__(self, bootstrap_servers: str, *, flush_timeout_s: float = 10.0, client_id: str = "nexpay-outbox-relay"):
        from confluent_kafka import Producer   # imported here: only the relay needs Kafka

        self._producer = Producer({
            "bootstrap.servers": bootstrap_servers,
            "client.id": client_id,
            "enable.idempotence": True,
            "acks": "all",
            "linger.ms": 5,
            "compression.type": "lz4",
            "message.timeout.ms": int(flush_timeout_s * 1000),
        })
        self._flush_timeout_s = flush_timeout_s

    def publish(self, messages: list[Message]) -> list[str | None]:
        results: list[str | None] = ["not acknowledged before timeout"] * len(messages)

        def on_delivery_for(i: int):
            def cb(err, _msg):
                results[i] = None if err is None else str(err)
            return cb

        for i, m in enumerate(messages):
            kwargs = dict(topic=m.topic, key=m.key.encode(), value=m.value,
                          headers=list(m.headers.items()), on_delivery=on_delivery_for(i))
            try:
                self._producer.produce(**kwargs)
            except BufferError:            # local queue full: drain callbacks, retry once
                self._producer.poll(1.0)
                try:
                    self._producer.produce(**kwargs)
                except BufferError as exc:
                    results[i] = f"local queue full: {exc}"
            except Exception as exc:        # noqa: BLE001 - e.g. KafkaException on a bad topic
                results[i] = f"{type(exc).__name__}: {exc}"
        self._producer.flush(self._flush_timeout_s)
        return results
