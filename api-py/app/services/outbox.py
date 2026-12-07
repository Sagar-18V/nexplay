"""
Transactional outbox: the write side of the transaction event stream (Phase 4).

The problem it solves: after a payment attempt settles we want an event on Kafka for
FraudRadar. Writing to Postgres and then to Kafka is a dual write; a crash between the two
loses the event, and publishing first can announce a payment that then rolls back.

So the event is just another row, written in the SAME transaction as the settle UPDATE
(payments.settle_transaction calls record_transaction_settled). Either both commit or
neither does. A separate relay (worker/outbox_tasks.py) publishes committed rows later.

Event contract: docs/events.md. Payloads never carry customer data (merchant `metadata`
can hold emails and phone numbers): ids, amounts, method, gateway, outcome, timing.
"""
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.serialization import iso_js
from app.db.models import OutboxEvent, PaymentIntent, Transaction, new_id, utcnow_ms

TRANSACTION_SETTLED = "transaction.settled"
SCHEMA_VERSION = 1


def _iso(value: datetime | None) -> str | None:
    return iso_js(value) if value is not None else None


def transaction_settled_payload(*, event_id: str, occurred_at: datetime, txn: Transaction,
                                intent: PaymentIntent, attempt: int) -> dict[str, Any]:
    """The v1 event body. Pure, so the contract is unit-tested without a database."""
    return {
        "eventId": event_id,
        "type": TRANSACTION_SETTLED,
        "version": SCHEMA_VERSION,
        "occurredAt": _iso(occurred_at),
        "data": {
            "transactionId": txn.id,
            "intentId": intent.id,
            "merchantId": intent.merchant_id,
            "status": str(txn.status),
            "amount": txn.amount,
            "currency": intent.currency,
            "method": str(intent.method),
            "gateway": str(txn.gateway),
            "attempt": attempt,
            "latencyMs": txn.latency_ms,
            "feeAmount": txn.fee_amount,
            "failureReason": txn.failure_reason,
            "intentCreatedAt": _iso(intent.created_at),
            "transactionCreatedAt": _iso(txn.created_at),
        },
    }


async def record_transaction_settled(session: AsyncSession, txn_id: str) -> OutboxEvent | None:
    """
    Queue a `transaction.settled` event for a transaction that was just settled in this
    session's transaction. Caller commits. No-op unless OUTBOX_ENABLED.
    """
    settings = get_settings()
    if not settings.outbox_enabled:
        return None
    # populate_existing: the settle was a bulk UPDATE, so any loaded Transaction is stale.
    row = (await session.execute(
        select(Transaction, PaymentIntent).join(PaymentIntent, PaymentIntent.id == Transaction.intent_id)
        .where(Transaction.id == txn_id).execution_options(populate_existing=True)
    )).one()
    txn, intent = row.Transaction, row.PaymentIntent
    # 1-based position among the intent's attempts: fallbacks (attempt 2, 3) are a signal.
    attempt = await session.scalar(
        select(func.count()).select_from(Transaction)
        .where(Transaction.intent_id == intent.id, Transaction.created_at <= txn.created_at)
    )
    event_id = new_id()
    event = OutboxEvent(
        id=event_id, topic=settings.transactions_topic, key=intent.merchant_id,
        event_type=TRANSACTION_SETTLED,
        payload=transaction_settled_payload(event_id=event_id, occurred_at=utcnow_ms(), txn=txn,
                                            intent=intent, attempt=int(attempt or 1)),
    )
    session.add(event)
    return event
