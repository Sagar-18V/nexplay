"""
Fraud flags: anomaly verdicts posted back by an out-of-band detector (FraudRadar).

Where this sits: FraudRadar consumes `transaction.settled` events from Kafka, scores them
with an Isolation Forest, and POSTs the anomalies to /v1/agent/fraud/flags with an agent
key that has the ADMIN-only `fraud:flag` scope. Flags land in a review queue
(/v1/fraud/flags) where a human confirms or dismisses each one.

What it deliberately does NOT do: block or reverse anything. An unsupervised model has no
labels and its scores drift, so it advises; the charge path stays rules-only, and money
moves only through a human's refund.
"""
import math
import re
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.db.enums import FraudFlagStatus
from app.db.models import FraudFlag, PaymentIntent, Transaction, utcnow_ms

SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
MAX_REASONS = 10
MAX_REASON_LEN = 200
MAX_ID_LEN = 64
MAX_NOTE = 1000
DECISIONS = {"CONFIRMED": FraudFlagStatus.CONFIRMED, "DISMISSED": FraudFlagStatus.DISMISSED}


def parse_flag(body: dict[str, Any]) -> dict[str, Any]:
    txn_id = body.get("transactionId")
    if not isinstance(txn_id, str) or not txn_id or len(txn_id) > MAX_ID_LEN:
        raise AppError("transactionId is required", 400)
    source = body.get("source")
    if not isinstance(source, str) or not SOURCE_RE.match(source):
        raise AppError("source must be 1-64 characters of letters, digits, '.', '_', ':' or '-'", 400)
    score = body.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) \
            or not 0 <= score <= 1:
        raise AppError("score must be a number from 0 to 1", 400)
    reasons = body.get("reasons", [])
    if not isinstance(reasons, list) or len(reasons) > MAX_REASONS or not all(
            isinstance(r, str) and 0 < len(r) <= MAX_REASON_LEN for r in reasons):
        raise AppError(f"reasons must be a list of at most {MAX_REASONS} strings of 1-{MAX_REASON_LEN} characters", 400)
    event_id = body.get("eventId")
    if event_id is not None and (not isinstance(event_id, str) or not event_id or len(event_id) > MAX_ID_LEN):
        raise AppError(f"eventId must be a string of at most {MAX_ID_LEN} characters", 400)
    return {"transaction_id": txn_id, "source": source, "score": float(score), "reasons": reasons,
            "event_id": event_id}


async def find_flag(session: AsyncSession, txn_id: str, source: str) -> FraudFlag | None:
    return await session.scalar(select(FraudFlag).where(
        FraudFlag.transaction_id == txn_id, FraudFlag.source == source).execution_options(populate_existing=True))


async def create_flag(session: AsyncSession, data: dict[str, Any], *, agent_key_id: str | None) -> tuple[FraudFlag, bool]:
    """-> (flag, created). Idempotent on (transactionId, source): a retry or a re-score of
    the same transaction returns the first flag, whatever its review state."""
    if (existing := await find_flag(session, data["transaction_id"], data["source"])) is not None:
        return existing, False
    merchant_id = await session.scalar(
        select(PaymentIntent.merchant_id).join(Transaction, Transaction.intent_id == PaymentIntent.id)
        .where(Transaction.id == data["transaction_id"]))
    if merchant_id is None:
        raise AppError("Transaction not found", 404)
    flag = FraudFlag(merchant_id=merchant_id, agent_key_id=agent_key_id, **data)
    session.add(flag)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()              # a concurrent duplicate won the unique index
        if (existing := await find_flag(session, data["transaction_id"], data["source"])) is not None:
            return existing, False
        raise
    return flag, True


async def review(session: AsyncSession, flag_id: str, *, reviewer_id: str, decision: Any, note: Any) -> FraudFlag:
    status = DECISIONS.get(decision) if isinstance(decision, str) else None
    if status is None:
        raise AppError("decision must be CONFIRMED or DISMISSED", 400)
    if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
        raise AppError(f"note must be a string of at most {MAX_NOTE} characters", 400)
    # Compare-and-set: two reviewers clicking at once can't both decide.
    won = await session.scalar(
        update(FraudFlag).where(FraudFlag.id == flag_id, FraudFlag.status == FraudFlagStatus.OPEN)
        .values(status=status, reviewed_by=reviewer_id, review_note=note, reviewed_at=utcnow_ms())
        .returning(FraudFlag.id))
    await session.commit()
    flag = await session.get(FraudFlag, flag_id, populate_existing=True)
    if flag is None:
        raise AppError("Fraud flag not found", 404)
    if won is None:
        raise AppError(f"Fraud flag was already reviewed ({flag.status})", 409)
    return flag
