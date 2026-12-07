"""
Transactional outbox + relay against a real Postgres (and, optionally, a real Kafka).

    TEST_DATABASE_URL=postgresql://nexpay:nexpay_dev@localhost:5432/nexpay pytest tests/integration
    # plus a live broker round trip (Redpanda or Kafka):
    TEST_KAFKA_BOOTSTRAP=localhost:9092 ...

What must hold:
  * an event exists if and only if the settle committed (same transaction);
  * the relay stamps publishedAt only for acknowledged messages and retries the rest;
  * only one relay runs at a time; old published rows are cleaned up.
"""
import asyncio
import json
import os
import time
import uuid
from datetime import timedelta

import pytest

DB_URL = os.getenv("TEST_DATABASE_URL")
KAFKA = os.getenv("TEST_KAFKA_BOOTSTRAP")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")

os.environ.setdefault("DATABASE_URL", DB_URL or "postgresql://u:p@localhost:1/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:1")

from sqlalchemy import create_engine, delete, select, text, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core.config import get_settings, to_async_dsn, to_sync_dsn  # noqa: E402
from app.db.enums import Gateway, PaymentMethod, PaymentStatus, TransactionStatus  # noqa: E402
from app.db.models import Merchant, OutboxEvent, PaymentIntent, Transaction, utcnow_ms  # noqa: E402
from app.services import outbox, payments  # noqa: E402
from app.services.gateways import GatewayResult  # noqa: E402
from app.services.outbox_relay import RELAY_LOCK_ID, InMemoryPublisher, KafkaPublisher, backlog, relay_once  # noqa: E402


@pytest.fixture
def outbox_on(monkeypatch):
    monkeypatch.setattr(outbox, "get_settings",
                        lambda: get_settings().model_copy(update={"outbox_enabled": True, "transactions_topic": TOPIC}))


TOPIC = f"nexpay.test.{uuid.uuid4().hex[:8]}"


@pytest.fixture
def sync_db():
    engine = create_engine(to_sync_dsn(DB_URL), poolclass=NullPool)
    with Session(engine, expire_on_commit=False) as s:
        # Isolate from other suites' rows: this suite owns the outbox while it runs.
        s.execute(delete(OutboxEvent))
        s.commit()
        yield s
    engine.dispose()


def run(coro_fn):
    async def wrapper():
        dsn, args = to_async_dsn(DB_URL)
        engine = create_async_engine(dsn, connect_args=args, poolclass=NullPool)
        try:
            return await coro_fn(lambda: AsyncSession(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
    return asyncio.run(wrapper())


async def _pending_txns(session, n=1, gateway=Gateway.RAZORX):
    tag = uuid.uuid4().hex[:10]
    merchant = Merchant(name="Outbox", email=f"outbox-{tag}@nexpay.test", password="x")
    intent = PaymentIntent(merchant=merchant, amount=42_000, method=PaymentMethod.CARD, idempotency_key=tag,
                           status=PaymentStatus.PROCESSING, metadata_={"email": "secret@example.com"})
    base = utcnow_ms()
    txns = [Transaction(intent=intent, gateway=gateway, amount=42_000, created_at=base + timedelta(milliseconds=i))
            for i in range(n)]
    session.add_all([merchant, intent, *txns])
    await session.commit()
    return merchant.id, intent.id, [t.id for t in txns]


OK = GatewayResult(success=True, gateway_txn_id="rzx_1", latency_ms=250, fee_amount=840)
DECLINED = GatewayResult(success=False, error="card_declined", latency_ms=180)


def _events(sync_db, txn_ids):
    sync_db.expire_all()
    rows = sync_db.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at)).all()
    return [r for r in rows if r.payload["data"]["transactionId"] in txn_ids]


def test_settle_writes_one_event_in_the_same_transaction(outbox_on, sync_db):
    async def body(new):
        async with new() as s:
            merchant_id, intent_id, (t1, t2) = await _pending_txns(s, n=2)
            assert await payments.settle_transaction(s, t1, 42_000, DECLINED)
            await s.commit()
            assert await payments.settle_transaction(s, t2, 42_000, OK)
            await s.commit()
            # A second settle of the same transaction loses the CAS and writes no event.
            assert not await payments.settle_transaction(s, t2, 42_000, OK)
            await s.commit()
            return merchant_id, intent_id, t1, t2
    merchant_id, intent_id, t1, t2 = run(body)
    first, second = _events(sync_db, {t1, t2})
    assert first.key == second.key == merchant_id and first.topic == TOPIC
    assert (first.payload["data"]["status"], first.payload["data"]["attempt"],
            first.payload["data"]["failureReason"]) == ("FAILED", 1, "card_declined")
    assert (second.payload["data"]["status"], second.payload["data"]["attempt"],
            second.payload["data"]["feeAmount"]) == ("SUCCESS", 2, 840)
    assert second.payload["eventId"] == second.id and second.published_at is None
    assert "secret@example.com" not in json.dumps(second.payload)


def test_rolled_back_settle_leaves_no_event(outbox_on, sync_db):
    async def body(new):
        async with new() as s:
            _, _, (t1,) = await _pending_txns(s)
            assert await payments.settle_transaction(s, t1, 42_000, OK)
            await s.rollback()                         # e.g. the ledger write failed
            return t1
    t1 = run(body)
    assert _events(sync_db, {t1}) == []


def test_outbox_off_writes_nothing(sync_db):
    async def body(new):
        async with new() as s:
            _, _, (t1,) = await _pending_txns(s)
            await payments.settle_transaction(s, t1, 42_000, OK)
            await s.commit()
            return t1
    t1 = run(body)
    assert _events(sync_db, {t1}) == []


def _settled(n):
    async def body(new):
        async with new() as s:
            _, _, txns = await _pending_txns(s, n=n)
            for t in txns:
                await payments.settle_transaction(s, t, 42_000, DECLINED)
                await s.commit()
            return txns
    return run(body)


def test_relay_publishes_in_order_and_stamps_rows(outbox_on, sync_db):
    txns = _settled(3)
    pub = InMemoryPublisher()
    report = relay_once(sync_db, pub, batch_size=10)
    assert (report.published, report.failed) == (3, 0)
    assert [json.loads(m.value)["data"]["transactionId"] for m in pub.sent] == txns
    assert all(r.published_at is not None for r in _events(sync_db, set(txns)))
    assert backlog(sync_db)["unpublished"] == 0
    assert relay_once(sync_db, pub).published == 0     # nothing left: no re-send


def test_relay_retries_what_the_broker_rejected(outbox_on, sync_db):
    txns = _settled(2)
    flaky = InMemoryPublisher(fail=lambda m: "broker down" if json.loads(m.value)["data"]["transactionId"] == txns[1] else None)
    report = relay_once(sync_db, flaky)
    assert (report.published, report.failed) == (1, 1)
    rows = {r.payload["data"]["transactionId"]: r for r in _events(sync_db, set(txns))}
    assert rows[txns[1]].published_at is None and rows[txns[1]].attempts == 1
    assert rows[txns[1]].last_error == "broker down"
    healthy = InMemoryPublisher()
    assert relay_once(sync_db, healthy).published == 1
    assert [json.loads(m.value)["data"]["transactionId"] for m in healthy.sent] == [txns[1]]


def test_only_one_relay_runs_at_a_time(outbox_on, sync_db):
    _settled(1)
    engine = create_engine(to_sync_dsn(DB_URL), poolclass=NullPool)
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": RELAY_LOCK_ID})
        report = relay_once(sync_db, InMemoryPublisher())
        assert report.skipped_locked and report.published == 0
        other.rollback()
    engine.dispose()
    assert relay_once(sync_db, InMemoryPublisher()).published == 1


def test_published_rows_are_cleaned_up_after_retention(outbox_on, sync_db):
    txns = _settled(2)
    relay_once(sync_db, InMemoryPublisher())
    old = [r.id for r in _events(sync_db, set(txns))][0]
    sync_db.execute(update(OutboxEvent).where(OutboxEvent.id == old)
                    .values(published_at=utcnow_ms() - timedelta(hours=100)))
    sync_db.commit()
    report = relay_once(sync_db, InMemoryPublisher(), retention=timedelta(hours=72))
    assert report.deleted == 1
    assert [r.id for r in _events(sync_db, set(txns))] != [] and old not in [r.id for r in _events(sync_db, set(txns))]


@pytest.mark.skipif(not KAFKA, reason="TEST_KAFKA_BOOTSTRAP not set")
def test_round_trip_through_a_real_broker(outbox_on, sync_db):
    from confluent_kafka import Consumer
    from confluent_kafka.admin import AdminClient, NewTopic

    admin = AdminClient({"bootstrap.servers": KAFKA})
    admin.create_topics([NewTopic(TOPIC, num_partitions=3, replication_factor=1)])[TOPIC].result(10)
    for _ in range(50):     # creation is async on the broker: wait until every partition has a leader
        parts = admin.list_topics(TOPIC, timeout=5).topics[TOPIC].partitions
        if len(parts) == 3 and all(p.leader >= 0 for p in parts.values()):
            break
        time.sleep(0.2)

    txns = _settled(3)
    # A freshly started broker can time out the first sends while it finishes booting
    # (idempotent producers need a producer id from it). In production the beat simply runs
    # the relay again; do the same here, and check nothing was lost or sent twice.
    publisher, published, errors = KafkaPublisher(KAFKA), 0, []
    deadline = time.monotonic() + 60
    while published < 3 and time.monotonic() < deadline:
        report = relay_once(sync_db, publisher)
        published += report.published
        errors += report.errors
    assert published == 3, errors

    consumer = Consumer({"bootstrap.servers": KAFKA, "group.id": f"test-{uuid.uuid4().hex[:6]}",
                         "auto.offset.reset": "earliest", "enable.auto.commit": False})
    consumer.subscribe([TOPIC])
    got = []
    try:
        for _ in range(60):
            msg = consumer.poll(0.5)
            if msg is None or msg.error():
                continue
            got.append(msg)
            if len(got) == 3:
                break
    finally:
        consumer.close()
        admin.delete_topics([TOPIC])
    bodies = [json.loads(m.value()) for m in got]
    assert [b["data"]["transactionId"] for b in bodies] == txns    # same key -> same partition -> in order
    assert len({m.partition() for m in got}) == 1
    assert dict(got[0].headers())["event-type"] == b"transaction.settled"
    assert got[0].key().decode() == bodies[0]["data"]["merchantId"]
