"""
D17: recover payment intents stranded in PROCESSING.

How an intent gets stuck: /process claims it (CREATED -> PROCESSING), then charges the
gateway outside any DB transaction. If the process dies before the outcome commits, nothing
ever moves the intent again. The customer may or may not have been charged.

Why not just retry the charge? Because "we don't know" is not "it failed". If the first
charge went through, a blind retry charges the customer twice. And why not just mark it
FAILED? Because if the charge went through, the merchant ships nothing and the customer
has paid for it, and our ledger is missing money that really moved.

So the sweeper asks the gateway, which knows. Every charge carries our transaction id as an
idempotency reference (gateways.process_payment), and the gateway records its outcome under
that reference. For each PENDING transaction on a stuck intent:

    gateway says SUCCEEDED  -> settle the transaction SUCCESS + write the capture ledger rows
    gateway says FAILED     -> settle it FAILED
    gateway never saw it    -> VOID the reference, then settle it FAILED

The void matters. "Not found" alone is not final: the request might still be in flight
(a stalled worker, a slow network). Voiding is an atomic first-writer-wins on the
gateway's side, so either the void lands first and that charge can never happen, or the
charge landed first and the void hands us its real outcome. Only then is FAILED safe.

The intent then becomes SUCCESS if any of its transactions captured money, else FAILED, and
the merchant gets the usual payment.success / payment.failed webhook marked "recovered".

We deliberately do NOT resume the fallback chain on a new gateway. That would start a fresh
charge long after the customer left checkout; failing cleanly and letting the merchant
retry with a new intent is the conservative choice for money.

Safety against the live request finishing at the same moment: all outcome writes go
through payments.settle_transaction / settle_intent, which are compare-and-set UPDATEs, so
a transaction is settled once, its ledger rows written once and its webhook sent once,
whichever side gets there first. Two sweepers can't work one intent either: each claims it
with a conditional UPDATE that only one of them can win.
"""
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.observability import _now_iso, log_json
from app.db.enums import PaymentStatus, TransactionStatus
from app.db.models import PaymentIntent, Transaction, utcnow_ms
from app.services.gateway_store import ChargeState, ChargeStore
from app.services.gateways import query_charge, result_from_record, void_charge
from app.services.payments import settle_intent, settle_transaction
from app.services.webhooks import emit_webhook_event

DEFAULT_BATCH = 100


@dataclass
class SweepReport:
    scanned: int = 0
    succeeded: list[str] = field(default_factory=list)   # intents recovered as SUCCESS
    failed: list[str] = field(default_factory=list)      # intents recovered as FAILED
    skipped: list[str] = field(default_factory=list)     # another worker / the live request had it
    needs_review: list[str] = field(default_factory=list)


async def find_stuck_intents(session: AsyncSession, *, older_than: timedelta, limit: int = DEFAULT_BATCH) -> list[str]:
    cutoff = utcnow_ms() - older_than
    rows = await session.scalars(
        select(PaymentIntent.id)
        .where(PaymentIntent.status == PaymentStatus.PROCESSING, PaymentIntent.updated_at < cutoff)
        .order_by(PaymentIntent.updated_at.asc()).limit(limit)
    )
    return list(rows)


async def _claim(session: AsyncSession, intent_id: str, older_than: timedelta) -> bool:
    """Take this intent for one recovery pass. Bumping updated_at makes a second sweeper's claim fail."""
    now = utcnow_ms()
    won = await session.scalar(
        update(PaymentIntent)
        .where(PaymentIntent.id == intent_id, PaymentIntent.status == PaymentStatus.PROCESSING,
               PaymentIntent.updated_at < now - older_than)
        .values(updated_at=now).returning(PaymentIntent.id)
    )
    await session.commit()
    return won is not None


def _log(level: str, event: str, **fields) -> None:
    log_json({"time": _now_iso(), "level": level, "task": "payments.recover_stuck", "event": event, **fields})


async def recover_intent(session: AsyncSession, store: ChargeStore, intent_id: str, *,
                         older_than: timedelta) -> str:
    """Resolve one stuck intent against the gateway. Returns SUCCESS, FAILED, skipped or needs_review."""
    if not await _claim(session, intent_id, older_than):
        return "skipped"

    intent = await session.get(PaymentIntent, intent_id, populate_existing=True)
    pending = (await session.scalars(
        select(Transaction).where(Transaction.intent_id == intent_id, Transaction.status == TransactionStatus.PENDING)
        .order_by(Transaction.created_at.asc()).execution_options(populate_existing=True)
    )).all()

    for txn in pending:
        gateway = txn.gateway.value
        record = await query_charge(gateway, txn.id, store)
        if record is None:
            record = await void_charge(gateway, txn.id, txn.amount, store)
        if record.state == ChargeState.SUCCEEDED and record.amount != txn.amount:
            # Money moved, but not the amount we asked for. Don't guess at the ledger: leave
            # the intent PROCESSING and shout. It is re-examined (and re-logged) next window.
            _log("error", "amount_mismatch", intentId=intent_id, transactionId=txn.id, gateway=gateway,
                 ourAmount=txn.amount, gatewayAmount=record.amount)
            await session.rollback()
            return "needs_review"
        settled = await settle_transaction(session, txn.id, txn.amount, result_from_record(record))
        _log("info", "transaction_reconciled", intentId=intent_id, transactionId=txn.id, gateway=gateway,
             gatewayState=record.state.value, applied=settled)

    txns = (await session.scalars(
        select(Transaction).where(Transaction.intent_id == intent_id).order_by(Transaction.created_at.asc())
        .execution_options(populate_existing=True)
    )).all()
    captured = next((t for t in txns if t.status == TransactionStatus.SUCCESS), None)
    intent_won = await settle_intent(session, intent_id, success=captured is not None)
    await session.commit()

    chain = [t.gateway.value for t in txns]
    if captured is not None:
        if intent_won:
            await emit_webhook_event(session, intent.merchant_id, "payment.success", {
                "intent_id": intent_id, "transaction_id": captured.id, "amount": intent.amount,
                "gateway": captured.gateway.value, "method": intent.method.value, "fallback_chain": chain,
                "recovered": True,
            })
        outcome = "SUCCESS"
    else:
        last = txns[-1] if txns else None
        if intent_won:
            await emit_webhook_event(session, intent.merchant_id, "payment.failed", {
                "intent_id": intent_id, "transaction_id": last.id if last else None, "amount": intent.amount,
                "gateway": last.gateway.value if last else None, "reason": last.failure_reason if last else None,
                "fallback_chain": chain, "exhausted": False, "recovered": True,
            })
        outcome = "FAILED"
    _log("info", "intent_recovered", intentId=intent_id, outcome=outcome, applied=intent_won)
    return outcome if intent_won else "skipped"


async def sweep_stuck_intents(session: AsyncSession, store: ChargeStore, *, older_than: timedelta,
                              limit: int = DEFAULT_BATCH) -> SweepReport:
    report = SweepReport()
    ids = await find_stuck_intents(session, older_than=older_than, limit=limit)
    report.scanned = len(ids)
    for intent_id in ids:
        try:
            outcome = await recover_intent(session, store, intent_id, older_than=older_than)
        except Exception as exc:  # noqa: BLE001 - one bad intent (or gateway outage) must not stall the rest
            await session.rollback()
            _log("error", "recovery_error", intentId=intent_id, error=repr(exc))
            outcome = "skipped"   # still PROCESSING, so the next window picks it up again
        {"SUCCESS": report.succeeded, "FAILED": report.failed, "needs_review": report.needs_review}.get(
            outcome, report.skipped).append(intent_id)
    return report
