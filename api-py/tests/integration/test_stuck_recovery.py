"""
D17: intents stuck in PROCESSING are recovered against the gateway, against a real Postgres.

Each test builds the exact state a crash leaves behind (intent PROCESSING, transaction
PENDING, and whatever the gateway recorded under that transaction id), runs the sweeper,
and checks the three things that must agree: intent status, transaction status, ledger.

The gateway record lives in an InMemoryChargeStore (same first-writer-wins semantics as
the Redis one), so this suite needs only Postgres, like the rest of tests/integration:
    TEST_DATABASE_URL=postgresql://nexpay:nexpay_dev@localhost:5432/nexpay pytest tests/integration
"""
import asyncio
import os
import uuid
from datetime import timedelta

import pytest

DB_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB_URL, reason="TEST_DATABASE_URL not set")

os.environ.setdefault("DATABASE_URL", DB_URL or "postgresql://u:p@localhost:1/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:1")

from sqlalchemy import func, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core.config import to_async_dsn  # noqa: E402
from app.db.enums import LedgerAccount, LedgerEntryType, PaymentMethod, PaymentStatus, TransactionStatus  # noqa: E402
from app.db.models import LedgerEntry, Merchant, PaymentIntent, Transaction, WebhookLog, utcnow_ms  # noqa: E402
from app.services import payments  # noqa: E402
from app.services.gateway_store import ChargeRecord, ChargeState, InMemoryChargeStore  # noqa: E402
from app.services.gateways import GatewayResult  # noqa: E402
from app.services.recovery import recover_intent, sweep_stuck_intents  # noqa: E402

WINDOW = timedelta(seconds=120)
AMOUNT = 50_000


# ------------------------------------------------------------------ harness
def run(coro_fn):
    """Each test gets its own loop + NullPool engine (asyncpg connections are loop-bound)."""
    async def wrapper():
        dsn, args = to_async_dsn(DB_URL)
        engine = create_async_engine(dsn, connect_args=args, poolclass=NullPool)
        try:
            await coro_fn(lambda: AsyncSession(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
    asyncio.run(wrapper())


async def make_stuck(session, *, txns, idle=timedelta(minutes=10), webhook_url=None, status=PaymentStatus.PROCESSING):
    """
    Persist what a crash leaves behind. `txns` = [(gateway, TransactionStatus), ...] in
    creation order. Returns (intent_id, [txn_id, ...]).
    """
    tag = uuid.uuid4().hex[:10]
    merchant = Merchant(name="Recovery", email=f"recovery-{tag}@nexpay.test", password="x", webhook_url=webhook_url)
    intent = PaymentIntent(merchant=merchant, amount=AMOUNT, method=PaymentMethod.CARD, idempotency_key=tag,
                           status=status)
    rows = []
    base = utcnow_ms() - idle
    for i, (gateway, st) in enumerate(txns):
        rows.append(Transaction(intent=intent, gateway=gateway, amount=AMOUNT, status=st,
                                failure_reason="card_declined" if st == TransactionStatus.FAILED else None,
                                created_at=base + timedelta(milliseconds=i)))
    session.add_all([merchant, intent, *rows])
    await session.commit()
    await session.execute(update(PaymentIntent).where(PaymentIntent.id == intent.id).values(updated_at=base))
    await session.commit()
    return intent.id, [t.id for t in rows]


async def state(session, intent_id):
    session.expire_all()
    intent = await session.get(PaymentIntent, intent_id, populate_existing=True)
    txns = (await session.scalars(select(Transaction).where(Transaction.intent_id == intent_id)
                                  .order_by(Transaction.created_at))).all()
    ledger = (await session.scalars(select(LedgerEntry).where(LedgerEntry.txn_id.in_([t.id for t in txns])))).all()
    return intent, txns, ledger


def succeeded(fee=1_000):
    return ChargeRecord(ChargeState.SUCCEEDED, AMOUNT, gateway_txn_id=f"rzx_{uuid.uuid4().hex[:8]}",
                        fee_amount=fee, latency_ms=300)


def assert_one_balanced_capture(ledger, txn_id, fee):
    assert {e.txn_id for e in ledger} == {txn_id}
    got = sorted((e.entry_type, e.account, e.amount) for e in ledger)
    assert got == sorted([(LedgerEntryType.DEBIT, LedgerAccount.CUSTOMER_RECEIVABLE, AMOUNT),
                          (LedgerEntryType.CREDIT, LedgerAccount.MERCHANT_PAYABLE, AMOUNT - fee),
                          (LedgerEntryType.CREDIT, LedgerAccount.PLATFORM_REVENUE, fee)])


# ------------------------------------------------------------------ crash scenarios
def test_charged_then_crashed_is_captured_with_its_ledger():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)])
            rec = succeeded(fee=1_000)
            store.records[("RAZORX", txn_id)] = rec

            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "SUCCESS"
            intent, (txn,), ledger = await state(s, intent_id)
            assert intent.status == PaymentStatus.SUCCESS
            assert (txn.status, txn.gateway_txn_id, txn.fee_amount) == (TransactionStatus.SUCCESS, rec.gateway_txn_id, 1_000)
            assert_one_balanced_capture(ledger, txn_id, 1_000)
    run(t)


def test_declined_then_crashed_fails_with_no_ledger():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)])
            store.records[("RAZORX", txn_id)] = ChargeRecord(ChargeState.FAILED, AMOUNT, error="bank_timeout")

            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "FAILED"
            intent, (txn,), ledger = await state(s, intent_id)
            assert (intent.status, txn.status, txn.failure_reason) == (
                PaymentStatus.FAILED, TransactionStatus.FAILED, "bank_timeout")
            assert ledger == []
    run(t)


def test_never_reached_gateway_is_voided_then_failed():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)])

            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "FAILED"
            intent, (txn,), ledger = await state(s, intent_id)
            assert (intent.status, txn.status, txn.failure_reason) == (
                PaymentStatus.FAILED, TransactionStatus.FAILED, "charge_voided")
            assert ledger == []
            # The reference is closed at the gateway: a request still in flight can't charge it now.
            assert store.records[("RAZORX", txn_id)].state == ChargeState.VOIDED
    run(t)


def test_crash_mid_fallback_uses_the_attempt_that_captured():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (t1, t2) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.FAILED),
                                                           ("PAYFLOW", TransactionStatus.PENDING)])
            store.records[("PAYFLOW", t2)] = succeeded(fee=600)

            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "SUCCESS"
            intent, txns, ledger = await state(s, intent_id)
            assert intent.status == PaymentStatus.SUCCESS
            assert [x.status for x in txns] == [TransactionStatus.FAILED, TransactionStatus.SUCCESS]
            assert_one_balanced_capture(ledger, t2, 600)
    run(t)


def test_crash_between_fallback_attempts_fails_without_charging_again():
    """Attempt 1 declined and committed, attempt 2 never created: nothing is pending."""
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, _ = await make_stuck(s, txns=[("RAZORX", TransactionStatus.FAILED)])
            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "FAILED"
            intent, txns, ledger = await state(s, intent_id)
            assert intent.status == PaymentStatus.FAILED and len(txns) == 1 and ledger == []
            assert store.records == {}   # recovery never starts a new charge
    run(t)


# ------------------------------------------------------------------ what the sweeper must leave alone
def test_recently_active_intent_is_left_to_the_live_request():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, _ = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)], idle=timedelta(seconds=5))
            report = await sweep_stuck_intents(s, store, older_than=WINDOW)
            assert intent_id not in report.succeeded + report.failed + report.skipped
            intent, (txn,), _ = await state(s, intent_id)
            assert (intent.status, txn.status) == (PaymentStatus.PROCESSING, TransactionStatus.PENDING)
            assert store.records == {}   # not even voided
    run(t)


def test_terminal_intents_are_never_touched():
    async def t(S):
        async with S() as s:
            intent_id, _ = await make_stuck(s, txns=[("RAZORX", TransactionStatus.FAILED)], status=PaymentStatus.FAILED)
            assert await recover_intent(s, InMemoryChargeStore(), intent_id, older_than=WINDOW) == "skipped"
    run(t)


def test_amount_mismatch_is_held_for_review_not_guessed():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)])
            store.records[("RAZORX", txn_id)] = ChargeRecord(ChargeState.SUCCEEDED, AMOUNT + 1, gateway_txn_id="rzx_x")

            assert await recover_intent(s, store, intent_id, older_than=WINDOW) == "needs_review"
            intent, (txn,), ledger = await state(s, intent_id)
            assert (intent.status, txn.status, ledger) == (PaymentStatus.PROCESSING, TransactionStatus.PENDING, [])
    run(t)


def test_sweep_reports_each_outcome():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            ok_id, (ok_txn,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)], idle=timedelta(days=3650))
            bad_id, _ = await make_stuck(s, txns=[("SWIFTPAY", TransactionStatus.PENDING)], idle=timedelta(days=3650))
            store.records[("RAZORX", ok_txn)] = succeeded()
            report = await sweep_stuck_intents(s, store, older_than=WINDOW, limit=1000)
            assert ok_id in report.succeeded and bad_id in report.failed
    run(t)


# ------------------------------------------------------------------ races
def test_two_sweepers_at_once_capture_exactly_once():
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)])
        store.records[("RAZORX", txn_id)] = succeeded()

        async def sweeper():
            async with S() as s:
                return await recover_intent(s, store, intent_id, older_than=WINDOW)

        outcomes = await asyncio.gather(*(sweeper() for _ in range(5)))
        assert sorted(outcomes) == ["SUCCESS"] + ["skipped"] * 4
        async with S() as s:
            _, _, ledger = await state(s, intent_id)
            assert_one_balanced_capture(ledger, txn_id, 1_000)
    run(t)


def _scripted_gateway(script, on_record=None):
    """
    Replace the gateway call made by /process. `script` is a list of GatewayResults, one per
    attempt. The outcome is recorded at the gateway first, then `on_record` runs (to put
    the sweeper in the middle of a live request), then the result is returned.
    """
    calls = []

    async def fake(gateway, amount, method, *, reference, store):
        result = script[len(calls)]
        calls.append(gateway)
        state_ = ChargeState.SUCCEEDED if result.success else ChargeState.FAILED
        stored = await store.put_if_absent(gateway, reference, ChargeRecord(
            state_, amount, gateway_txn_id=result.gateway_txn_id, fee_amount=result.fee_amount,
            latency_ms=result.latency_ms, error=result.error))
        if on_record:
            await on_record()
        return GatewayResult(stored.state == ChargeState.SUCCEEDED, result.latency_ms,
                             gateway_txn_id=stored.gateway_txn_id, fee_amount=stored.fee_amount, error=stored.error)
    return fake, calls


def test_live_request_finishing_after_recovery_does_not_double_book(monkeypatch):
    """The request stalls past the window after the gateway captured; the sweeper settles it first."""
    sent = []
    monkeypatch.setattr("app.worker.tasks.deliver_webhook.apply_async", lambda *a, **k: sent.append(k))

    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)],
                                                    status=PaymentStatus.CREATED, webhook_url="https://hooks.example.com/x")
            merchant_id = (await s.get(PaymentIntent, intent_id)).merchant_id

        async def sweeper_runs_now():
            async with S() as s2:
                assert await recover_intent(s2, store, intent_id, older_than=timedelta(0)) == "SUCCESS"

        fake, _ = _scripted_gateway([GatewayResult(True, 300, gateway_txn_id="rzx_live", fee_amount=1_000)],
                                    on_record=sweeper_runs_now)
        monkeypatch.setattr(payments, "process_payment", fake)
        async with S() as s:
            await payments.process_intent(s, merchant_id=merchant_id, intent_id=intent_id, store=store)
            intent, (txn,), ledger = await state(s, intent_id)
            assert (intent.status, txn.status, txn.gateway_txn_id) == (PaymentStatus.SUCCESS, TransactionStatus.SUCCESS, "rzx_live")
            assert_one_balanced_capture(ledger, txn_id, 1_000)
            hooks = (await s.scalars(select(WebhookLog).where(WebhookLog.merchant_id == merchant_id))).all()
            assert [h.event for h in hooks] == ["payment.success"] and hooks[0].payload["recovered"] is True
    run(t)
    assert len(sent) == 1


def test_live_request_stops_falling_back_once_recovery_finished_the_intent(monkeypatch):
    """Recovery wrote the intent off mid-chain: the live request must not charge another gateway."""
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, _ = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)], status=PaymentStatus.CREATED)
            merchant_id = (await s.get(PaymentIntent, intent_id)).merchant_id

        async def sweeper_runs_now():
            async with S() as s2:
                assert await recover_intent(s2, store, intent_id, older_than=timedelta(0)) == "FAILED"

        fake, calls = _scripted_gateway([GatewayResult(False, 300, error="bank_timeout"),
                                         GatewayResult(True, 300, gateway_txn_id="pfl_x", fee_amount=0)],
                                        on_record=sweeper_runs_now)
        monkeypatch.setattr(payments, "process_payment", fake)
        async with S() as s:
            await payments.process_intent(s, merchant_id=merchant_id, intent_id=intent_id, store=store)
            intent, txns, ledger = await state(s, intent_id)
            assert calls == ["RAZORX"]                       # no second charge
            assert intent.status == PaymentStatus.FAILED and len(txns) == 1 and ledger == []
    run(t)


def test_happy_path_process_still_captures_once(monkeypatch):
    """Regression: the normal /process path through the new compare-and-set writes."""
    async def t(S):
        store = InMemoryChargeStore()
        async with S() as s:
            intent_id, (txn_id,) = await make_stuck(s, txns=[("RAZORX", TransactionStatus.PENDING)], status=PaymentStatus.CREATED)
            merchant_id = (await s.get(PaymentIntent, intent_id)).merchant_id
        fake, _ = _scripted_gateway([GatewayResult(False, 200, error="card_declined"),
                                     GatewayResult(True, 300, gateway_txn_id="pfl_ok", fee_amount=600)])
        monkeypatch.setattr(payments, "process_payment", fake)
        async with S() as s:
            result = await payments.process_intent(s, merchant_id=merchant_id, intent_id=intent_id, store=store)
            assert [t.status for t in result.transactions] == [TransactionStatus.FAILED, TransactionStatus.SUCCESS]
            intent, txns, ledger = await state(s, intent_id)
            assert intent.status == PaymentStatus.SUCCESS
            assert_one_balanced_capture(ledger, txns[1].id, 600)
            # Both attempts are on record at the gateway under their own transaction ids.
            assert {ref for (_, ref) in store.records} == {t.id for t in txns}
            assert await s.scalar(select(func.count()).select_from(LedgerEntry)
                                  .where(LedgerEntry.txn_id == txn_id)) == 0
    run(t)
