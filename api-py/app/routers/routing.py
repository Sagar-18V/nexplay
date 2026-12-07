"""
Routing policy: the gateway weights, as versioned data a human controls (Alembic 0004).

  GET  /v1/routing/policy                        the ACTIVE weights (any role)
  GET  /v1/routing/policies?status=PROPOSED      history and proposals (any role)
  GET  /v1/routing/policies/{id}                 one version or proposal (any role)
  POST /v1/routing/policies                      propose new weights (ADMIN)
  POST /v1/routing/policies/{id}/approve         activate a proposal as the next version (ADMIN)
  POST /v1/routing/policies/{id}/reject          decline a proposal (ADMIN)
  POST /v1/routing/policies/{id}/restore         re-activate an earlier version's weights (ADMIN)
  GET  /v1/routing/stats?windowMinutes=60        per gateway x method success rate and latency

Routing is platform-wide (every merchant's payments use the same gateways), so changing it
is an ADMIN action; merchants can read it, as the dashboard's routing page already does.
Agents propose through /v1/agent/routing/* with a `routing:propose` key and can never
approve: approval needs a human's JWT.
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
from app.db.enums import RoutingPolicyStatus
from app.db.models import RoutingPolicy
from app.routers.payments import parse_status
from app.services import routing as routing_service

router = APIRouter(prefix="/v1/routing")

is_admin = require_role("ADMIN")
MAX_NOTE = 1000


def policy_json(row: RoutingPolicy) -> dict:
    return to_json(row)


async def _note(request: Request) -> str | None:
    note = (await json_body(request)).get("note")
    if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
        raise AppError(f"note must be a string of at most {MAX_NOTE} characters", 400)
    return note


@router.get("/policy")
async def get_policy(_: CurrentMerchant = Depends(authenticate), session: AsyncSession = Depends(get_session)):
    return {"success": True, "data": await routing_service.active_policy_view(session)}


@router.get("/policies")
async def list_policies(request: Request, _: CurrentMerchant = Depends(authenticate),
                        session: AsyncSession = Depends(get_session)):
    limit, offset = pagination(request.query_params)
    status = parse_status(request.query_params.get("status"), RoutingPolicyStatus)
    where = [RoutingPolicy.status == status] if status else []
    rows = await session.scalars(select(RoutingPolicy).where(*where)
                                 .order_by(RoutingPolicy.created_at.desc(), RoutingPolicy.id).limit(limit).offset(offset))
    total = await session.scalar(select(func.count()).select_from(RoutingPolicy).where(*where))
    return {"success": True, "data": [policy_json(r) for r in rows],
            "meta": {"total": total, "limit": limit, "offset": offset}}


@router.get("/policies/{policy_id}")
async def get_policy_by_id(policy_id: str, _: CurrentMerchant = Depends(authenticate),
                           session: AsyncSession = Depends(get_session)):
    row = await session.get(RoutingPolicy, policy_id)
    if row is None:
        raise AppError("Routing policy not found", 404)
    return {"success": True, "data": policy_json(row)}


@router.post("/policies", status_code=201, dependencies=[Depends(rate_limit("write"))])
async def propose(request: Request, merchant: CurrentMerchant = Depends(is_admin),
                  session: AsyncSession = Depends(get_session)):
    body = await json_body(request)
    weights = routing_service.parse_weights(body.get("weights"))
    rationale = routing_service.parse_rationale(body.get("rationale"), required=True)
    row = await routing_service.create_proposal(session, weights=weights, rationale=rationale,
                                                proposed_by=merchant.id)
    await session.commit()
    return {"success": True, "data": policy_json(row)}


@router.post("/policies/{policy_id}/approve", dependencies=[Depends(rate_limit("write"))])
async def approve(policy_id: str, request: Request, merchant: CurrentMerchant = Depends(is_admin),
                  session: AsyncSession = Depends(get_session)):
    note = await _note(request)
    row = await routing_service.approve(session, policy_id=policy_id, decided_by=merchant.id, note=note)
    return {"success": True, "data": policy_json(row)}


@router.post("/policies/{policy_id}/reject", dependencies=[Depends(rate_limit("write"))])
async def reject(policy_id: str, request: Request, merchant: CurrentMerchant = Depends(is_admin),
                 session: AsyncSession = Depends(get_session)):
    note = await _note(request)
    row = await routing_service.reject(session, policy_id=policy_id, decided_by=merchant.id, note=note)
    return {"success": True, "data": policy_json(row)}


@router.post("/policies/{policy_id}/restore", status_code=201, dependencies=[Depends(rate_limit("write"))])
async def restore(policy_id: str, request: Request, merchant: CurrentMerchant = Depends(is_admin),
                  session: AsyncSession = Depends(get_session)):
    note = await _note(request)
    row = await routing_service.restore(session, policy_id=policy_id, decided_by=merchant.id, note=note)
    return {"success": True, "data": policy_json(row)}


@router.get("/stats")
async def stats(request: Request, _: CurrentMerchant = Depends(authenticate),
                session: AsyncSession = Depends(get_session)):
    window = routing_service.parse_window(request.query_params.get("windowMinutes"))
    return {"success": True, "data": await routing_service.gateway_stats(session, window)}
