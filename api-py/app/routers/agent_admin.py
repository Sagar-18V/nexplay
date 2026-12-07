"""
The human side of agent access. Merchant JWT only (an agent key can't reach any of this,
so an agent can never mint keys, widen its own scopes or approve its own refunds).

  POST /v1/agent-keys                       create a scoped key (plaintext returned ONCE)
  GET  /v1/agent-keys                       list keys
  POST /v1/agent-keys/{id}/revoke           revoke (idempotent; keys are never deleted)
  GET  /v1/agent-approvals?status=PENDING   refund requests from agents
  POST /v1/agent-approvals/{id}/approve     create the refund
  POST /v1/agent-approvals/{id}/reject      decline it
  GET  /v1/agent-audit                      the audit log

Mutations need role ADMIN or MERCHANT (a VIEWER can look, not act).
"""
from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_access import ADMIN_ONLY_SCOPES, ALL_SCOPES, generate_key
from app.core.db import get_session
from app.core.errors import AppError
from app.core.http import json_body, pagination
from app.core.rate_limit import rate_limit
from app.core.security import CurrentMerchant, authenticate, require_role
from app.core.serialization import to_json
from app.db.enums import AgentAuditOutcome, RefundApprovalStatus
from app.db.models import AgentAuditLog, AgentKey, RefundApproval, utcnow_ms
from app.routers.payments import parse_status
from app.services import refunds as refund_service

router = APIRouter()

can_act = require_role("ADMIN", "MERCHANT")
KEY_FIELDS = ["id", "merchantId", "name", "keyPrefix", "scopes", "createdAt", "lastUsedAt", "revokedAt"]
MAX_NOTE = 1000


# ====================================================================== keys
@router.post("/v1/agent-keys", status_code=201, dependencies=[Depends(rate_limit("write"))])
async def create_agent_key(request: Request, merchant: CurrentMerchant = Depends(can_act),
                           session: AsyncSession = Depends(get_session)):
    body = await json_body(request)
    name, scopes = body.get("name"), body.get("scopes")
    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise AppError("name is required (1-100 characters)", 400)
    if (not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes)
            or not set(scopes) <= set(ALL_SCOPES)):
        raise AppError(f"scopes must be a non-empty list drawn from: {', '.join(ALL_SCOPES)}", 400)
    if set(scopes) & ADMIN_ONLY_SCOPES and merchant.role != "ADMIN":
        raise AppError(f"Only an ADMIN can grant: {', '.join(sorted(ADMIN_ONLY_SCOPES))}", 403)

    plaintext, prefix, digest = generate_key()
    key = AgentKey(merchant_id=merchant.id, name=name.strip(), key_prefix=prefix, key_hash=digest,
                   scopes=sorted(set(scopes)))
    session.add(key)
    await session.commit()
    return {"success": True, "data": {**to_json(key, fields=KEY_FIELDS), "key": plaintext,
                                      "warning": "Store this key now. It cannot be shown again."}}


@router.get("/v1/agent-keys")
async def list_agent_keys(merchant: CurrentMerchant = Depends(authenticate),
                          session: AsyncSession = Depends(get_session)):
    keys = await session.scalars(
        select(AgentKey).where(AgentKey.merchant_id == merchant.id).order_by(AgentKey.created_at.desc()))
    return {"success": True, "data": [to_json(k, fields=KEY_FIELDS) for k in keys]}


@router.post("/v1/agent-keys/{key_id}/revoke", dependencies=[Depends(rate_limit("write"))])
async def revoke_agent_key(key_id: str, merchant: CurrentMerchant = Depends(can_act),
                           session: AsyncSession = Depends(get_session)):
    key = await session.scalar(select(AgentKey).where(AgentKey.id == key_id, AgentKey.merchant_id == merchant.id))
    if key is None:
        raise AppError("Agent key not found", 404)
    if key.revoked_at is None:
        key.revoked_at = utcnow_ms()
        await session.commit()
    return {"success": True, "data": to_json(key, fields=KEY_FIELDS)}


# ====================================================================== approvals
@router.get("/v1/agent-approvals")
async def list_approvals(request: Request, merchant: CurrentMerchant = Depends(authenticate),
                         session: AsyncSession = Depends(get_session)):
    limit, offset = pagination(request.query_params)
    status = parse_status(request.query_params.get("status"), RefundApprovalStatus)
    where = [RefundApproval.merchant_id == merchant.id]
    if status:
        where.append(RefundApproval.status == status)
    rows = await session.scalars(select(RefundApproval).where(*where)
                                 .order_by(RefundApproval.created_at.desc()).limit(limit).offset(offset))
    total = await session.scalar(select(func.count()).select_from(RefundApproval).where(*where))
    return {"success": True, "data": [to_json(a) for a in rows],
            "meta": {"total": total, "limit": limit, "offset": offset}}


async def _note(request: Request) -> str | None:
    note = (await json_body(request)).get("note")
    if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
        raise AppError(f"note must be a string of at most {MAX_NOTE} characters", 400)
    return note


@router.post("/v1/agent-approvals/{approval_id}/approve", dependencies=[Depends(rate_limit("write"))])
async def approve_refund(approval_id: str, request: Request, merchant: CurrentMerchant = Depends(can_act),
                         session: AsyncSession = Depends(get_session)):
    """
    One transaction: lock the approval row, confirm it's still PENDING, create the refund
    (re-running the over-refund check under the transaction row lock), mark APPROVED.
    Two people clicking Approve at once: the second waits on the row lock, then sees
    APPROVED and gets a 409. If the refund no longer fits (another refund landed since the
    request), nothing is written and the request stays PENDING for a human to reject.
    The refund's idempotency key is derived from the approval id, so even a bug that got
    past the lock could not create a second refund for the same approval.
    """
    note = await _note(request)
    approval = await session.scalar(
        select(RefundApproval).where(RefundApproval.id == approval_id, RefundApproval.merchant_id == merchant.id)
        .with_for_update())
    if approval is None:
        raise AppError("Refund request not found", 404)
    if approval.status != RefundApprovalStatus.PENDING:
        raise AppError(f"Refund request is already {approval.status.value}", 409)

    try:
        refund = await refund_service.insert_refund_locked(
            session, merchant_id=merchant.id, txn_id=approval.transaction_id, amount=approval.amount,
            reason=approval.reason, idempotency_key=f"agent-approval:{approval.id}")
        approval.status = RefundApprovalStatus.APPROVED
        approval.refund_id = refund.id
        approval.decided_by = merchant.id
        approval.decided_at = utcnow_ms()
        approval.decision_note = note
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise AppError("Refund request is already being processed", 409) from None

    await refund_service.enqueue_refund(refund.id)
    return {"success": True, "data": {**to_json(approval), "refund": to_json(refund)}}


@router.post("/v1/agent-approvals/{approval_id}/reject", dependencies=[Depends(rate_limit("write"))])
async def reject_refund(approval_id: str, request: Request, merchant: CurrentMerchant = Depends(can_act),
                        session: AsyncSession = Depends(get_session)):
    note = await _note(request)
    rejected = await session.scalar(
        update(RefundApproval)
        .where(RefundApproval.id == approval_id, RefundApproval.merchant_id == merchant.id,
               RefundApproval.status == RefundApprovalStatus.PENDING)
        .values(status=RefundApprovalStatus.REJECTED, decided_by=merchant.id, decided_at=utcnow_ms(),
                decision_note=note)
        .returning(RefundApproval.id))
    await session.commit()
    approval = await session.scalar(
        select(RefundApproval).where(RefundApproval.id == approval_id, RefundApproval.merchant_id == merchant.id)
        .execution_options(populate_existing=True))
    if approval is None:
        raise AppError("Refund request not found", 404)
    if rejected is None:
        raise AppError(f"Refund request is already {approval.status.value}", 409)
    return {"success": True, "data": to_json(approval)}


# ====================================================================== audit
@router.get("/v1/agent-audit")
async def list_audit(request: Request, merchant: CurrentMerchant = Depends(authenticate),
                     session: AsyncSession = Depends(get_session)):
    q = request.query_params
    limit, offset = pagination(q, default_limit=50)
    where = [AgentAuditLog.merchant_id == merchant.id]
    if q.get("agentKeyId"):
        where.append(AgentAuditLog.agent_key_id == q["agentKeyId"])
    if q.get("tool"):
        where.append(AgentAuditLog.tool == q["tool"])
    if raw := q.get("outcome"):
        try:
            where.append(AgentAuditLog.outcome == AgentAuditOutcome(raw))
        except ValueError:
            raise AppError(f"outcome must be one of: {', '.join(o.value for o in AgentAuditOutcome)}", 400) from None
    rows = await session.scalars(select(AgentAuditLog).where(*where)
                                 .order_by(AgentAuditLog.created_at.desc(), AgentAuditLog.id)
                                 .limit(limit).offset(offset))
    total = await session.scalar(select(func.count()).select_from(AgentAuditLog).where(*where))
    return {"success": True, "data": [to_json(r) for r in rows],
            "meta": {"total": total, "limit": limit, "offset": offset}}
