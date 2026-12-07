"""
/v1/agent/* — the API behind the MCP server. One route per MCP tool:

  POST /v1/agent/payments                create_payment         payments:write   (idempotent)
  GET  /v1/agent/payments/{intentId}     check_payment_status   payments:read
  POST /v1/agent/refunds                 request_refund         refunds:request  (idempotent,
                                                                                  human approval)
  GET  /v1/agent/ledger                  query_ledger           ledger:read
  GET  /v1/agent/me                      whoami                 (any valid key)
  GET  /v1/agent/routing/policy          get_routing_policy     routing:read     (ADMIN keys)
  GET  /v1/agent/routing/stats           get_routing_stats      routing:read     (ADMIN keys)
  POST /v1/agent/routing/proposals       propose_routing_policy routing:propose  (idempotent,
                                                                                  human approval)
  POST /v1/agent/fraud/flags             flag_transaction       fraud:flag       (ADMIN keys,
                                                                                  idempotent per
                                                                                  txn + source)

Authenticated with an agent key (`Authorization: Bearer npk_...`), never a merchant JWT,
and every call is audited (see app/core/agent_access.py).
"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_access import (
    FRAUD_FLAG, LEDGER_READ, PAYMENTS_READ, PAYMENTS_WRITE, REFUNDS_REQUEST, ROUTING_PROPOSE, ROUTING_READ, agent_call,
)
from app.core.db import get_session
from app.core.errors import AppError
from app.core.http import RawError, json_body
from app.core.serialization import to_json
from app.db.enums import LedgerEntryType, PaymentStatus, RefundApprovalStatus
from app.db.models import LedgerEntry, PaymentIntent, Refund, RefundApproval, RoutingPolicy, Transaction
from app.services import fraud_flags
from app.services import payments as payment_service
from app.services import refunds as refund_service
from app.services import routing as routing_service
from app.services.webhooks import emit_webhook_event

router = APIRouter(prefix="/v1/agent")

MAX_KEY_LEN = 255
LEDGER_MAX_LIMIT = 200


def _idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if not key:
        raise AppError("Idempotency-Key header is required", 400)
    if len(key) > MAX_KEY_LEN:
        raise AppError(f"Idempotency-Key must be at most {MAX_KEY_LEN} characters", 400)
    return key


async def _intent_view(session: AsyncSession, merchant_id: str, intent_id: str) -> dict:
    """An intent with its transactions and their refunds: everything an agent needs to answer
    "did this payment go through, and has anything been refunded?" in one call."""
    intent = await session.scalar(
        select(PaymentIntent).where(PaymentIntent.id == intent_id, PaymentIntent.merchant_id == merchant_id)
        .execution_options(populate_existing=True)
    )
    if intent is None:
        raise AppError("Payment intent not found", 404)   # another merchant's id looks the same
    txns = (await session.scalars(
        select(Transaction).where(Transaction.intent_id == intent.id)
        .order_by(Transaction.created_at.asc()).execution_options(populate_existing=True)
    )).all()
    refunds = (await session.scalars(
        select(Refund).where(Refund.transaction_id.in_([t.id for t in txns])).order_by(Refund.created_at.asc())
    )).all() if txns else []
    pending = (await session.scalars(
        select(RefundApproval).where(RefundApproval.transaction_id.in_([t.id for t in txns]),
                                     RefundApproval.status == RefundApprovalStatus.PENDING)
    )).all() if txns else []
    return {**to_json(intent), "transactions": [to_json(t) for t in txns],
            "refunds": [to_json(r) for r in refunds],
            "pendingRefundRequests": [to_json(a) for a in pending]}


# ====================================================================== whoami
@router.get("/me")
async def whoami(request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="whoami", scope=None) as call:
        p = call.principal
        return {"success": True, "data": {"keyId": p.key_id, "keyPrefix": p.key_prefix, "name": p.name,
                                          "merchantId": p.merchant_id, "scopes": sorted(p.scopes)}}


# ====================================================================== create_payment
@router.post("/payments")
async def create_payment(request: Request, session: AsyncSession = Depends(get_session)):
    """
    Create AND charge, idempotently. For an agent "create a payment" means "take the money",
    so this is create-intent + process in one call. A retry with the same Idempotency-Key:
      * intent already charged/failed  -> returns it as-is (200), no second charge;
      * intent exists but was never processed (the first call died in between) -> processes
        it now, through the same atomic CREATED->PROCESSING claim (D13), so two racing
        retries still charge exactly once.
    """
    async with agent_call(request, session, tool="create_payment", scope=PAYMENTS_WRITE, tier="write") as call:
        call.idempotency_key = request.headers.get("idempotency-key")
        body = await json_body(request)
        call.args = {k: body.get(k) for k in ("amount", "method", "currency", "metadata") if k in body}
        key = _idempotency_key(request)
        merchant_id = call.principal.merchant_id

        created = await payment_service.create_intent(
            session, merchant_id=merchant_id, raw_amount=body.get("amount"), method=body.get("method"),
            currency=body.get("currency", "INR"), metadata=body.get("metadata"), idempotency_key=key,
        )
        if created.intent.status == PaymentStatus.CREATED:
            try:
                await payment_service.process_intent(session, merchant_id=merchant_id, intent_id=created.intent.id)
            except RawError as exc:
                # A concurrent retry claimed it first: that call is charging; report state.
                if not (exc.status == 422 and "cannot process" in exc.message):
                    raise
        data = await _intent_view(session, merchant_id, created.intent.id)
        call.status = 200 if created.replayed else 201
        return JSONResponse({"success": True, "data": {**data, "replayed": created.replayed}},
                            status_code=call.status)


# ====================================================================== check_payment_status
@router.get("/payments/{intent_id}")
async def check_payment_status(intent_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="check_payment_status", scope=PAYMENTS_READ) as call:
        call.args = {"intentId": intent_id}
        return {"success": True, "data": await _intent_view(session, call.principal.merchant_id, intent_id)}


# ====================================================================== request_refund
@router.post("/refunds")
async def request_refund(request: Request, session: AsyncSession = Depends(get_session)):
    """
    An agent can only ASK for a refund. This records a PENDING approval and notifies the
    merchant (webhook `refund.approval_requested`); nothing reaches the gateway until a
    human approves it via POST /v1/agent-approvals/{id}/approve.

    The refundable amount is checked now (fast feedback, counting other pending requests)
    and again, under a row lock, at approval time, which is the check that actually counts.
    Retrying with the same Idempotency-Key returns the same request, with its current status.
    """
    async with agent_call(request, session, tool="request_refund", scope=REFUNDS_REQUEST, tier="write") as call:
        call.idempotency_key = request.headers.get("idempotency-key")
        body = await json_body(request)
        call.args = {k: body.get(k) for k in ("transactionId", "amount", "reason") if k in body}
        key = _idempotency_key(request)
        merchant_id = call.principal.merchant_id

        if (existing := await _find_approval(session, merchant_id, key)) is not None:
            return _approval_response(existing, replayed=True)

        txn_id = body.get("transactionId")
        if not isinstance(txn_id, str) or not txn_id:
            raise AppError("transactionId is required", 400)
        amount, reason = refund_service.validate_refund_input(body.get("amount"), body.get("reason"))

        captured, committed = await refund_service.refundable_amount(
            session, merchant_id=merchant_id, txn_id=txn_id, lock=False)
        pending = await session.scalar(
            select(func.coalesce(func.sum(RefundApproval.amount), 0))
            .where(RefundApproval.transaction_id == txn_id, RefundApproval.status == RefundApprovalStatus.PENDING)
        )
        if committed + pending + amount > captured:
            raise AppError(f"Refund exceeds refundable amount. Captured: {captured}, already committed: "
                           f"{committed}, pending approval: {pending}, requested: {amount}", 422)

        approval = RefundApproval(merchant_id=merchant_id, agent_key_id=call.principal.key_id,
                                  transaction_id=txn_id, amount=amount, reason=reason, idempotency_key=key)
        session.add(approval)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()          # a concurrent retry with the same key won
            if (existing := await _find_approval(session, merchant_id, key)) is not None:
                return _approval_response(existing, replayed=True)
            raise

        await emit_webhook_event(session, merchant_id, "refund.approval_requested", {
            "approval_id": approval.id, "transaction_id": txn_id, "amount": amount, "reason": reason,
            "agent": call.principal.name,
        })
        call.status = 202
        return _approval_response(approval, replayed=False)


async def _find_approval(session: AsyncSession, merchant_id: str, key: str) -> RefundApproval | None:
    return await session.scalar(select(RefundApproval).where(
        RefundApproval.merchant_id == merchant_id, RefundApproval.idempotency_key == key))


def _approval_response(approval: RefundApproval, *, replayed: bool) -> JSONResponse:
    notes = {
        RefundApprovalStatus.PENDING: "Waiting for a human to approve. No money has moved.",
        RefundApprovalStatus.APPROVED: "Approved: the refund was created (see refundId).",
        RefundApprovalStatus.REJECTED: "Rejected by a human. No refund will be made.",
    }
    return JSONResponse({"success": True, "data": {**to_json(approval), "replayed": replayed,
                                                   "note": notes[approval.status]}},
                        status_code=200 if replayed else 202)


# ====================================================================== query_ledger
def _parse_day(raw: str | None, name: str) -> date | None:
    if raw in (None, ""):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise AppError(f"{name} must be a date (YYYY-MM-DD)", 400) from None


@router.get("/ledger")
async def query_ledger(request: Request, session: AsyncSession = Depends(get_session)):
    """
    Ledger entries for the agent's merchant, filtered by intentId, transactionId and/or a
    UTC date range (inclusive). `summary` aggregates the WHOLE filter (not just this page)
    per account, and `balanced` says whether debits equal credits across it.
    """
    async with agent_call(request, session, tool="query_ledger", scope=LEDGER_READ) as call:
        q = request.query_params
        call.args = {k: q[k] for k in ("intentId", "transactionId", "from", "to", "limit") if k in q}
        start, end = _parse_day(q.get("from"), "from"), _parse_day(q.get("to"), "to")
        if start and end and start > end:
            raise AppError("from must be on or before to", 400)
        try:
            limit = int(q.get("limit", "50"))
        except ValueError:
            raise AppError("limit must be an integer", 400) from None
        if not 1 <= limit <= LEDGER_MAX_LIMIT:
            raise AppError(f"limit must be between 1 and {LEDGER_MAX_LIMIT}", 400)

        where = [PaymentIntent.merchant_id == call.principal.merchant_id]
        if q.get("intentId"):
            where.append(PaymentIntent.id == q["intentId"])
        if q.get("transactionId"):
            where.append(Transaction.id == q["transactionId"])
        if start:
            where.append(LedgerEntry.created_at >= datetime(start.year, start.month, start.day))
        if end:
            where.append(LedgerEntry.created_at < datetime(end.year, end.month, end.day) + timedelta(days=1))

        def scoped(stmt):
            return (stmt.join(Transaction, Transaction.id == LedgerEntry.txn_id)
                    .join(PaymentIntent, PaymentIntent.id == Transaction.intent_id).where(*where))

        entries = (await session.scalars(
            scoped(select(LedgerEntry)).order_by(LedgerEntry.created_at.desc(), LedgerEntry.id).limit(limit)
        )).all()
        totals = (await session.execute(
            scoped(select(LedgerEntry.account, LedgerEntry.entry_type, func.sum(LedgerEntry.amount),
                          func.count())).group_by(LedgerEntry.account, LedgerEntry.entry_type)
        )).all()

        summary: dict[str, dict[str, int]] = {}
        debits = credits = count = 0
        for account, entry_type, amount, n in totals:
            acc = summary.setdefault(account.value, {"debit": 0, "credit": 0})
            acc["debit" if entry_type == LedgerEntryType.DEBIT else "credit"] += int(amount)
            count += n
            if entry_type == LedgerEntryType.DEBIT:
                debits += int(amount)
            else:
                credits += int(amount)
        return {"success": True, "data": {
            "entries": [to_json(e) for e in entries],
            "summary": {"accounts": summary, "totalDebits": debits, "totalCredits": credits,
                        "balanced": debits == credits, "entryCount": count},
            "meta": {"limit": limit, "returned": len(entries)},
        }}


# ====================================================================== routing policy
# The routing-policy agent's tools. It reads stats and the active weights, and PROPOSES new
# weights; a human approves them via POST /v1/routing/policies/{id}/approve. The proposal
# passes the same validation as an admin's. An agent key can't reach the approve route.
@router.get("/routing/policy")
async def get_routing_policy(request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="get_routing_policy", scope=ROUTING_READ):
        return {"success": True, "data": await routing_service.active_policy_view(session)}


@router.get("/routing/stats")
async def get_routing_stats(request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="get_routing_stats", scope=ROUTING_READ) as call:
        window = request.query_params.get("windowMinutes")
        call.args = {"windowMinutes": window} if window is not None else None
        return {"success": True,
                "data": await routing_service.gateway_stats(session, routing_service.parse_window(window))}


@router.post("/routing/proposals")
async def propose_routing_policy(request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="propose_routing_policy", scope=ROUTING_PROPOSE,
                          tier="write") as call:
        call.idempotency_key = request.headers.get("idempotency-key")
        body = await json_body(request)
        call.args = {k: body.get(k) for k in ("weights", "rationale") if k in body}
        key = _idempotency_key(request)
        merchant_id = call.principal.merchant_id

        if (existing := await _find_proposal(session, merchant_id, key)) is not None:
            return _proposal_response(existing, replayed=True)
        weights = routing_service.parse_weights(body.get("weights"))
        rationale = routing_service.parse_rationale(body.get("rationale"), required=True)
        proposal = await routing_service.create_proposal(
            session, weights=weights, rationale=rationale, proposed_by=merchant_id,
            agent_key_id=call.principal.key_id, idempotency_key=key)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()          # a concurrent retry with the same key won
            if (existing := await _find_proposal(session, merchant_id, key)) is not None:
                return _proposal_response(existing, replayed=True)
            raise
        call.status = 202
        return _proposal_response(proposal, replayed=False)


async def _find_proposal(session: AsyncSession, merchant_id: str, key: str) -> RoutingPolicy | None:
    return await session.scalar(select(RoutingPolicy).where(
        RoutingPolicy.proposed_by == merchant_id, RoutingPolicy.idempotency_key == key))


def _proposal_response(row: RoutingPolicy, *, replayed: bool) -> JSONResponse:
    notes = {
        "PROPOSED": "Waiting for a human to approve. Routing has not changed.",
        "ACTIVE": f"Approved: this is routing version {row.version}.",
        "SUPERSEDED": f"Was approved as version {row.version}; a later version has replaced it.",
        "REJECTED": "Rejected by a human. Routing did not change.",
    }
    return JSONResponse({"success": True, "data": {**to_json(row), "replayed": replayed,
                                                   "note": notes[row.status.value]}},
                        status_code=200 if replayed else 202)


# ====================================================================== fraud flags
# FraudRadar's way back in. It scored a transaction.settled event as anomalous; the flag
# goes to a human review queue (/v1/fraud/flags). Nothing here blocks or refunds anything.
@router.post("/fraud/flags")
async def flag_transaction(request: Request, session: AsyncSession = Depends(get_session)):
    async with agent_call(request, session, tool="flag_transaction", scope=FRAUD_FLAG, tier="write") as call:
        body = await json_body(request)
        call.args = {k: body.get(k) for k in ("transactionId", "source", "score", "reasons", "eventId") if k in body}
        data = fraud_flags.parse_flag(body)
        flag, created = await fraud_flags.create_flag(session, data, agent_key_id=call.principal.key_id)
        call.status = 201 if created else 200
        return JSONResponse(status_code=call.status, content={
            "success": True, "data": to_json(flag), "replayed": not created})
