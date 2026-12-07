"""
Refund creation, shared by the merchant API (/v1/refunds) and agent refund approvals.

Moved from routers/refunds.py. Split into steps because the two callers need different
transaction boundaries:
  * the merchant route validates, inserts and commits on its own;
  * approving an agent's refund request inserts the Refund INSIDE the transaction that
    flips the approval to APPROVED, so "approved" and "refund exists" can never disagree.

`insert_refund_locked` never commits: the caller owns the transaction and must enqueue
the Celery task only after its commit (a worker could otherwise read before the row exists).
"""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.errors import AppError
from app.db.enums import RefundStatus, TransactionStatus
from app.db.models import PaymentIntent, Refund, Transaction
from app.services.payments import INT4_MAX


async def find_refund_replay(session: AsyncSession, key: str, merchant_id: str) -> Refund | None:
    """Replay within the merchant's key namespace (Alembic 0002). Express leaked across merchants (D20)."""
    return await session.scalar(select(Refund).where(
        Refund.merchant_id == merchant_id, Refund.idempotency_key == key))


def validate_refund_input(amount, reason) -> tuple[int, str | None]:
    if isinstance(amount, float) and amount.is_integer():
        amount = int(amount)                       # JSON 100.0 is the integer 100 in JS
    if isinstance(amount, bool) or not isinstance(amount, int) or not 0 < amount <= INT4_MAX:
        raise AppError("Refund amount must be a positive integer (paise)", 400)
    if reason is not None and not isinstance(reason, str):
        raise AppError("reason must be a string", 400)   # Express: Prisma 500 (D1 class)
    return amount, reason


async def refundable_amount(session: AsyncSession, *, merchant_id: str, txn_id: str,
                            lock: bool) -> tuple[int, int]:
    """
    (captured, committed) for a merchant's successful transaction, else 404/422.
    With lock=True the transaction row is locked FOR UPDATE, so concurrent partial
    refunds serialize and the caller's invariant check can't be raced.
    """
    stmt = (
        select(Transaction.id, Transaction.amount, Transaction.status, PaymentIntent.merchant_id)
        .join(PaymentIntent, PaymentIntent.id == Transaction.intent_id)
        .where(Transaction.id == txn_id)
    )
    if lock:
        stmt = stmt.with_for_update(of=Transaction)
    row = (await session.execute(stmt)).one_or_none()
    if row is None or row.merchant_id != merchant_id:
        raise AppError("Transaction not found", 404)          # don't leak existence
    if row.status != TransactionStatus.SUCCESS:
        raise AppError("Only successful transactions can be refunded", 422)

    # Money promised is money committed: every non-FAILED refund counts.
    committed = await session.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0))
        .where(Refund.transaction_id == txn_id, Refund.status != RefundStatus.FAILED)
    )
    return row.amount, committed


def check_not_over_refunded(captured: int, committed: int, amount: int) -> None:
    if committed + amount > captured:
        raise AppError(f"Refund exceeds refundable amount. Captured: {captured}, "
                       f"already committed: {committed}, requested: {amount}", 422)


async def insert_refund_locked(session: AsyncSession, *, merchant_id: str, txn_id: str, amount: int,
                               reason: str | None, idempotency_key: str) -> Refund:
    """
    Over-refund protection, exactly as Express: lock the transaction row, check the
    invariant INSIDE the lock, then add the refund. Does not commit (see module doc).
    """
    captured, committed = await refundable_amount(session, merchant_id=merchant_id, txn_id=txn_id, lock=True)
    check_not_over_refunded(captured, committed, amount)
    refund = Refund(transaction_id=txn_id, merchant_id=merchant_id, amount=amount, reason=reason,
                    idempotency_key=idempotency_key)
    session.add(refund)
    await session.flush()   # assigns nothing server-side, but surfaces constraint errors here
    return refund


async def enqueue_refund(refund_id: str) -> None:
    """Call only AFTER the commit that made the refund visible."""
    from app.worker.refund_tasks import process_refund_task
    await run_in_threadpool(process_refund_task.apply_async, args=[refund_id], queue="refunds")
