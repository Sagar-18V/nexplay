"""
Fraud review queue (Phase 4): flags FraudRadar posted back, for humans to decide on.

  GET  /v1/fraud/flags?status=OPEN         ADMIN: every merchant's flags; MERCHANT: their own
  GET  /v1/fraud/flags/{id}                same visibility rule; includes the transaction
  POST /v1/fraud/flags/{id}/review         ADMIN: {"decision": "CONFIRMED"|"DISMISSED", "note"}

Detectors post flags through /v1/agent/fraud/flags (agent key with `fraud:flag`); they can
never review one. Reviewing records a decision only: refunds stay a separate action.
"""
from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import AppError
from app.core.http import json_body, pagination
from app.core.rate_limit import rate_limit
from app.core.security import CurrentMerchant, authenticate, require_role
from app.core.serialization import to_json
from app.db.enums import FraudFlagStatus
from app.db.models import FraudFlag, PaymentIntent, Transaction
from app.routers.payments import parse_status
from app.services import fraud_flags

router = APIRouter(prefix="/v1/fraud")
is_admin = require_role("ADMIN")


def _visible(merchant: CurrentMerchant) -> list:
    return [] if merchant.role == "ADMIN" else [FraudFlag.merchant_id == merchant.id]


@router.get("/flags")
async def list_flags(request: Request, merchant: CurrentMerchant = Depends(authenticate),
                     session: AsyncSession = Depends(get_session)):
    limit, offset = pagination(request.query_params)
    status = parse_status(request.query_params.get("status"), FraudFlagStatus)
    where = _visible(merchant) + ([FraudFlag.status == status] if status else [])
    rows = (await session.execute(
        select(FraudFlag, Transaction, PaymentIntent)
        .join(Transaction, Transaction.id == FraudFlag.transaction_id)
        .join(PaymentIntent, PaymentIntent.id == Transaction.intent_id)
        .where(*where).order_by(FraudFlag.created_at.desc(), FraudFlag.id).limit(limit).offset(offset)
    )).all()
    total = await session.scalar(select(func.count()).select_from(FraudFlag).where(*where))
    return {"success": True, "data": [_flag_view(r.FraudFlag, r.Transaction, r.PaymentIntent) for r in rows],
            "meta": {"total": total, "limit": limit, "offset": offset}}


@router.get("/flags/{flag_id}")
async def get_flag(flag_id: str, merchant: CurrentMerchant = Depends(authenticate),
                   session: AsyncSession = Depends(get_session)):
    row = (await session.execute(
        select(FraudFlag, Transaction, PaymentIntent)
        .join(Transaction, Transaction.id == FraudFlag.transaction_id)
        .join(PaymentIntent, PaymentIntent.id == Transaction.intent_id)
        .where(FraudFlag.id == flag_id, *_visible(merchant))
    )).one_or_none()
    if row is None:
        raise AppError("Fraud flag not found", 404)   # another merchant's flag looks the same
    return {"success": True, "data": _flag_view(row.FraudFlag, row.Transaction, row.PaymentIntent)}


@router.post("/flags/{flag_id}/review", dependencies=[Depends(rate_limit("write"))])
async def review_flag(flag_id: str, request: Request, merchant: CurrentMerchant = Depends(is_admin),
                      session: AsyncSession = Depends(get_session)):
    body = await json_body(request)
    flag = await fraud_flags.review(session, flag_id, reviewer_id=merchant.id,
                                    decision=body.get("decision"), note=body.get("note"))
    return {"success": True, "data": to_json(flag)}


def _flag_view(flag: FraudFlag, txn: Transaction, intent: PaymentIntent) -> dict:
    return {**to_json(flag), "transaction": {
        "id": txn.id, "intentId": intent.id, "status": str(txn.status), "gateway": str(txn.gateway),
        "amount": txn.amount, "currency": intent.currency, "method": str(intent.method),
        "failureReason": txn.failure_reason}}
