"""
/v1/refunds — port of refund.routes.js + refund.service.js.
Reads moved in Step 4; creating a refund (which now enqueues a Celery task instead of
a BullMQ job) in Step 6. Express applies NO rate limit to these routes; neither do we.
"""
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import AppError
from app.core.http import json_body, pagination
from app.core.security import CurrentMerchant, authenticate
from app.core.serialization import to_json
from app.db.enums import RefundStatus
from app.db.models import Refund
from app.routers.payments import parse_status
from app.services import refunds as refund_service

router = APIRouter(prefix="/v1/refunds")


@router.get("")
async def list_refunds(
    request: Request,
    merchant: CurrentMerchant = Depends(authenticate),
    session: AsyncSession = Depends(get_session),
):
    limit, offset = pagination(request.query_params)
    status = parse_status(request.query_params.get("status"), RefundStatus)

    where = [Refund.merchant_id == merchant.id]
    if status:
        where.append(Refund.status == status)

    refunds = await session.scalars(
        select(Refund).where(*where).order_by(Refund.created_at.desc()).limit(limit).offset(offset)
    )
    total = await session.scalar(select(func.count()).select_from(Refund).where(*where))
    return {"success": True, "data": [to_json(r) for r in refunds],
            "meta": {"total": total, "limit": limit, "offset": offset}}


@router.get("/{refund_id}")
async def get_refund(
    refund_id: str,
    merchant: CurrentMerchant = Depends(authenticate),
    session: AsyncSession = Depends(get_session),
):
    refund = await session.scalar(
        select(Refund).where(Refund.id == refund_id, Refund.merchant_id == merchant.id)
    )
    if refund is None:
        raise AppError("Refund not found", 404)
    return {"success": True, "data": to_json(refund)}


# ====================================================================== create (Step 6)
# Logic in app/services/refunds.py (shared with agent refund approvals).
@router.post("/transactions/{txn_id}")
async def create_refund(
    txn_id: str,
    request: Request,
    merchant: CurrentMerchant = Depends(authenticate),
    session: AsyncSession = Depends(get_session),
):
    key = request.headers.get("idempotency-key")
    if not key:
        raise AppError("Idempotency-Key header is required", 400)
    if (existing := await refund_service.find_refund_replay(session, key, merchant.id)) is not None:
        return _replay_response(existing)

    body = await json_body(request)
    amount, reason = refund_service.validate_refund_input(body.get("amount"), body.get("reason"))
    try:
        refund = await refund_service.insert_refund_locked(
            session, merchant_id=merchant.id, txn_id=txn_id, amount=amount, reason=reason, idempotency_key=key)
        await session.commit()                                # releases the row lock
    except IntegrityError:
        await session.rollback()                              # concurrent same-key create (D12 class)
        if (existing := await refund_service.find_refund_replay(session, key, merchant.id)) is not None:
            return _replay_response(existing)
        raise

    # Enqueue AFTER commit, never inside the transaction: a worker could otherwise pick
    # the job up before the row is visible.
    await refund_service.enqueue_refund(refund.id)
    return JSONResponse({"success": True, "data": to_json(refund)}, status_code=202)


def _replay_response(refund: Refund) -> JSONResponse:
    return JSONResponse({"success": True, "data": to_json(refund)}, status_code=200)
