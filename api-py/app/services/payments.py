"""
Payment writes, shared by the merchant API (/v1/payments) and the agent API (/v1/agent).

Moved here verbatim from routers/payments.py so that an AI agent going through the MCP
server hits the SAME validation, idempotency and double-charge protection as a merchant
integration. Two callers, one implementation: a fix here fixes both.

Findings referenced below are logged in MIGRATION.md:
  * D12 concurrent creates with one Idempotency-Key -> resolved as a replay, not a 500
  * D13 concurrent /process on one intent -> exactly one caller can claim it
  * D14 keys are unique per merchant (Alembic 0002)
  * D17 a crash mid-charge no longer strands the intent: the transaction id is sent to the
        gateway as an idempotency reference, and outcomes are compare-and-set writes that
        the recovery sweeper (services/recovery.py) shares
"""
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.http import RawError, js_truthy
from app.db.enums import PaymentMethod, PaymentStatus, TransactionStatus
from app.db.models import GatewayStat, PaymentIntent, Transaction, new_id, utcnow_ms
from app.core.redis import get_redis
from app.services.gateway_store import ChargeStore, RedisChargeStore
from app.services.gateways import GatewayResult, process_payment
from app.services.ledger import write_capture_entries
from app.services import outbox
from app.services.routing import FALLBACK_ORDER_BASE, active_policy, route_payment
from app.services.webhooks import emit_webhook_event

INT4_MAX = 2_147_483_647  # amount is INTEGER (paise); Express lets Prisma 500 above this


# ====================================================================== create
@dataclass
class CreatedIntent:
    intent: PaymentIntent
    txn: Transaction | None   # None on replay (Express returns the bare intent then)
    replayed: bool


def parse_amount(value) -> int | None:
    """Number.isInteger(amount) && amount > 0, where JSON 100.0 is the integer 100 in JS."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    value = int(value)
    return value if 0 < value <= INT4_MAX else None


async def find_intent_replay(session: AsyncSession, key: str, merchant_id: str) -> PaymentIntent | None:
    """
    Idempotent replay within the merchant's own key namespace (Alembic 0002). Before Step 7
    keys were global: Express leaked another merchant's intent here (D14) and Steps 5-6
    answered 409. Now another merchant's identical key is simply a different request.
    """
    return await session.scalar(select(PaymentIntent).where(
        PaymentIntent.merchant_id == merchant_id, PaymentIntent.idempotency_key == key))


async def create_intent(session: AsyncSession, *, merchant_id: str, raw_amount, method, currency,
                        metadata, idempotency_key: str | None) -> CreatedIntent:
    # Same checks, same order, same messages as Express (all via next(err): with requestId).
    if not (js_truthy(raw_amount) and js_truthy(method)):
        raise AppError("amount and method are required", 400)
    amount = parse_amount(raw_amount)
    if amount is None:
        raise AppError("amount must be a positive integer (paise)", 400)
    key = idempotency_key
    if not key:
        raise AppError("Idempotency-Key header is required", 400)

    # Replay is checked BEFORE validating method/currency, exactly like Express.
    if (existing := await find_intent_replay(session, key, merchant_id)) is not None:
        return CreatedIntent(existing, None, True)

    # Express hands these to Prisma unvalidated -> 500 with internals (D1 class). 400 instead.
    try:
        method_enum = PaymentMethod(method)
    except (ValueError, TypeError):
        raise AppError(f"method must be one of: {', '.join(m.value for m in PaymentMethod)}", 400) from None
    if not isinstance(currency, str):
        raise AppError("currency must be a string", 400)

    gateway = route_payment(method_enum.value, amount, weights=(await active_policy(session)).weights)
    intent = PaymentIntent(merchant_id=merchant_id, amount=amount, currency=currency, method=method_enum,
                           idempotency_key=key, metadata_=metadata)
    txn = Transaction(intent=intent, gateway=gateway, amount=amount, status=TransactionStatus.PENDING)
    session.add_all([intent, txn])
    try:
        await session.commit()
    except IntegrityError:
        # D12: a concurrent request won the race for this key. Express surfaced Prisma's
        # P2002 as a 500 with source code; resolve it as the idempotent replay it is.
        await session.rollback()
        if (existing := await find_intent_replay(session, key, merchant_id)) is not None:
            return CreatedIntent(existing, None, True)
        raise
    return CreatedIntent(intent, txn, False)


# ====================================================================== process
@dataclass
class ProcessResult:
    gateway: str
    tried: list[str]
    transactions: list[Transaction]


async def _upsert_gateway_stat(session: AsyncSession, gateway: str, method: PaymentMethod, *,
                               success: bool, latency_ms: int) -> None:
    """
    Prisma's upsert is find-then-write (two round trips); ON CONFLICT is atomic.
    Same values as Express, including its quirk: on success avgLatencyMs is set to the
    LATEST latency, not averaged. Kept for parity; worth fixing deliberately later.
    """
    now = utcnow_ms()
    if success:
        insert_values = {"success_count": 1, "failure_count": 0, "avg_latency_ms": latency_ms}
        on_conflict = {GatewayStat.success_count: GatewayStat.success_count + 1,
                       GatewayStat.avg_latency_ms: latency_ms, GatewayStat.last_updated: now}
    else:
        insert_values = {"success_count": 0, "failure_count": 1, "avg_latency_ms": 0}
        on_conflict = {GatewayStat.failure_count: GatewayStat.failure_count + 1, GatewayStat.last_updated: now}
    stmt = pg_insert(GatewayStat).values(id=new_id(), gateway=gateway, method=method, last_updated=now,
                                         **insert_values)
    await session.execute(stmt.on_conflict_do_update(
        index_elements=[GatewayStat.gateway, GatewayStat.method], set_=on_conflict))


# ---------------------------------------------------------------- outcome writes (D17)
# Two code paths can now finish an intent: the live /process request and the recovery
# sweeper (services/recovery.py). Both write outcomes ONLY through these compare-and-set
# UPDATEs, so whichever arrives second is a no-op: a transaction is settled once, its
# ledger rows are written once, and the webhook fires once.

async def settle_transaction(session: AsyncSession, txn_id: str, amount: int, result: GatewayResult) -> bool:
    """
    PENDING -> SUCCESS/FAILED, exactly once. On success the capture ledger rows are added in
    the SAME transaction (caller commits). Returns False if someone else settled it first.
    """
    values = {"latency_ms": result.latency_ms}
    if result.success:
        values |= {"status": TransactionStatus.SUCCESS, "gateway_txn_id": result.gateway_txn_id,
                   "fee_amount": result.fee_amount}
    else:
        values |= {"status": TransactionStatus.FAILED, "failure_reason": result.error}
    won = await session.scalar(
        update(Transaction).where(Transaction.id == txn_id, Transaction.status == TransactionStatus.PENDING)
        .values(**values).returning(Transaction.id)
    )
    if won is not None and result.success:
        write_capture_entries(session, txn_id=txn_id, amount=amount, fee_amount=result.fee_amount or 0)
    if won is not None:
        # Phase 4: the event rides in the same transaction as the settle (transactional
        # outbox), so it is published if and only if this outcome commits.
        await outbox.record_transaction_settled(session, txn_id)
    return won is not None


async def settle_intent(session: AsyncSession, intent_id: str, *, success: bool) -> bool:
    """
    PROCESSING -> SUCCESS/FAILED. Success is sticky and also wins over FAILED: if money
    moved at the gateway after the intent was already written off (a request that stalled
    past the recovery window, see recovery.py), the intent must say SUCCESS to match the
    ledger. The reverse never happens: nothing marks a captured payment FAILED.
    """
    allowed = [PaymentStatus.PROCESSING, PaymentStatus.FAILED] if success else [PaymentStatus.PROCESSING]
    won = await session.scalar(
        update(PaymentIntent).where(PaymentIntent.id == intent_id, PaymentIntent.status.in_(allowed))
        .values(status=PaymentStatus.SUCCESS if success else PaymentStatus.FAILED, updated_at=utcnow_ms())
        .returning(PaymentIntent.id)
    )
    return won is not None


async def _still_ours(session: AsyncSession, intent_id: str) -> bool:
    """
    Heartbeat before each fallback attempt: bump updated_at so the sweeper's idle clock
    restarts, and confirm the intent is still PROCESSING. If recovery already finished it,
    stop: charging another gateway now could take money for an intent that says FAILED.
    """
    alive = await session.scalar(
        update(PaymentIntent).where(PaymentIntent.id == intent_id, PaymentIntent.status == PaymentStatus.PROCESSING)
        .values(updated_at=utcnow_ms()).returning(PaymentIntent.id)
    )
    await session.commit()
    return alive is not None


@dataclass
class _Attempts:
    txn: Transaction
    result: GatewayResult | None
    tried: list[str]
    exhausted: bool
    superseded: bool = False   # recovery finished the intent while we were working


async def _attempt_with_fallback(session: AsyncSession, intent: PaymentIntent, first: Transaction,
                                 store: ChargeStore) -> _Attempts:
    """Port of attemptWithFallback(): up to 3 gateways, outside any DB transaction."""
    tried: list[str] = []
    gateway = first.gateway.value
    txn, result = first, None
    for attempt in range(3):
        if attempt > 0:
            if not await _still_ours(session, intent.id):
                return _Attempts(txn, result, tried, False, superseded=True)
            txn = Transaction(intent_id=intent.id, gateway=gateway, amount=intent.amount)
            session.add(txn)
            await session.commit()
        tried.append(gateway)

        # The transaction id is the gateway idempotency reference: the gateway records the
        # outcome under it, which is what lets recovery find out what happened after a crash.
        result = await process_payment(gateway, intent.amount, intent.method.value, reference=txn.id, store=store)
        if result.success:
            return _Attempts(txn, result, tried, False)

        await settle_transaction(session, txn.id, intent.amount, result)
        await session.commit()

        remaining = [g for g in FALLBACK_ORDER_BASE if g not in tried]
        if not remaining:
            break
        weights = (await active_policy(session)).weights
        gateway = route_payment(intent.method.value, intent.amount, exclude=tried, weights=weights) or remaining[0]
    return _Attempts(txn, result, tried, True)


def default_charge_store() -> ChargeStore:
    return RedisChargeStore(get_redis())


async def process_intent(session: AsyncSession, *, merchant_id: str, intent_id: str,
                         store: ChargeStore | None = None) -> ProcessResult:
    store = store or default_charge_store()
    # D13 fix: claim the intent with ONE conditional UPDATE. Express read the status, checked
    # it in JS, then wrote PROCESSING, so N concurrent calls could all pass the check and
    # charge the customer N times (reproduced: 5 of 8 rounds, up to 4x). Exactly one caller
    # can flip CREATED -> PROCESSING; everyone else sees it as already PROCESSING.
    claimed = await session.scalar(
        update(PaymentIntent)
        .where(PaymentIntent.id == intent_id, PaymentIntent.merchant_id == merchant_id,
               PaymentIntent.status == PaymentStatus.CREATED)
        .values(status=PaymentStatus.PROCESSING, updated_at=utcnow_ms())
        .returning(PaymentIntent.id)
    )
    await session.commit()

    if claimed is None:
        intent = await session.get(PaymentIntent, intent_id)
        if intent is None or intent.merchant_id != merchant_id:
            raise RawError(404, "Intent not found")
        raise RawError(422, f"Intent is {intent.status.value}, cannot process")

    intent = await session.get(PaymentIntent, intent_id, populate_existing=True)
    # populate_existing: when create + process run in ONE session (the agent API does), the
    # identity map still holds the Transaction exactly as constructed, gateway as a plain
    # str. Reload it from the row so every caller sees the same typed values.
    pending = await session.scalar(
        select(Transaction).where(Transaction.intent_id == intent.id,
                                  Transaction.status == TransactionStatus.PENDING).limit(1)
        .execution_options(populate_existing=True)
    )
    if pending is None:
        # Express checks this before writing PROCESSING; we claimed first, so hand it back.
        await session.execute(update(PaymentIntent)
                              .where(PaymentIntent.id == intent.id, PaymentIntent.status == PaymentStatus.PROCESSING)
                              .values(status=PaymentStatus.CREATED, updated_at=utcnow_ms()))
        await session.commit()
        raise RawError(422, "No pending transaction on this intent")

    run = await _attempt_with_fallback(session, intent, pending, store)
    txn, result, tried = run.txn, run.result, run.tried
    gateway = txn.gateway.value if hasattr(txn.gateway, "value") else txn.gateway

    # Persist the outcome atomically: transaction + intent + ledger + stats commit together.
    # Each write is a compare-and-set, so if recovery got here first nothing is applied twice.
    if run.superseded:
        pass
    elif result.success:
        txn_won = await settle_transaction(session, txn.id, intent.amount, result)
        if txn_won:
            await _upsert_gateway_stat(session, gateway, intent.method, success=True, latency_ms=result.latency_ms)
        intent_won = await settle_intent(session, intent.id, success=True)
        await session.commit()
        if intent_won:
            await emit_webhook_event(session, intent.merchant_id, "payment.success", {
                "intent_id": intent.id, "transaction_id": txn.id, "amount": intent.amount,
                "gateway": gateway, "method": intent.method.value, "fallback_chain": tried,
            })
    else:
        # The failed transaction was already settled inside the fallback loop.
        await _upsert_gateway_stat(session, gateway, intent.method, success=False, latency_ms=result.latency_ms)
        intent_won = await settle_intent(session, intent.id, success=False)
        await session.commit()
        if intent_won:
            await emit_webhook_event(session, intent.merchant_id, "payment.failed", {
                "intent_id": intent.id, "transaction_id": txn.id, "amount": intent.amount,
                "gateway": gateway, "reason": result.error, "fallback_chain": tried, "exhausted": run.exhausted,
            })

    all_txns = (await session.scalars(
        select(Transaction).where(Transaction.intent_id == intent.id).order_by(Transaction.created_at.asc())
        .execution_options(populate_existing=True)   # outcomes were written with Core UPDATEs
    )).all()
    return ProcessResult(gateway=gateway, tried=tried, transactions=list(all_txns))
