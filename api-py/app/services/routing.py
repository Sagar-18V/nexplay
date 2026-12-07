"""
Gateway routing: weighted random selection, with the weights held as versioned data.

The selection itself is the port of modules/routing/routing.service.js: weight ORDER (it
decides who wins a roll at a boundary), the >₹10k SwiftPay penalty and the `exclude`
behaviour are copied exactly. `rng` is injectable so tests can pin outcomes.

What changed (Alembic 0004): the weights live in `routing_policies`, one ACTIVE version at
a time. A change is PROPOSED (by an admin, or by an AI agent through /v1/agent), and only a
human can approve it. That is what lets the routing-policy agent tune routing without ever
being able to change it on its own.

Hot path: create_intent and every fallback hop need the weights, so the active policy is
cached in-process for POLICY_TTL_S seconds. Approval clears this process's cache at once;
other API processes pick the new version up within the TTL. If the table has no ACTIVE row
(it always should), routing falls back to DEFAULT_WEIGHTS rather than failing payments.
"""
import math
import random
import time
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.serialization import to_json
from app.db.enums import Gateway, PaymentMethod, RoutingPolicyStatus, TransactionStatus
from app.db.models import PaymentIntent, RoutingPolicy, Transaction, utcnow_ms

# Ordered (gateway, weight) pairs per method. Version 1 of the policy table holds the same.
Weights = dict[str, list[tuple[str, int]]]

DEFAULT_WEIGHTS: Weights = {
    "CARD": [("RAZORX", 40), ("STRIPEIN", 35), ("PAYFLOW", 15), ("SWIFTPAY", 10)],
    "UPI": [("RAZORX", 60), ("PAYFLOW", 30), ("STRIPEIN", 5), ("SWIFTPAY", 5)],
    "NET_BANKING": [("RAZORX", 45), ("PAYFLOW", 35), ("STRIPEIN", 10), ("SWIFTPAY", 10)],
    "WALLET": [("SWIFTPAY", 40), ("RAZORX", 30), ("PAYFLOW", 20), ("STRIPEIN", 10)],
}
FALLBACK_ORDER_BASE = ["RAZORX", "STRIPEIN", "PAYFLOW", "SWIFTPAY"]
WEIGHT_TOTAL = 100
MAX_RATIONALE = 2000
POLICY_TTL_S = 5.0

_rng = random.Random()


# ====================================================================== selection
def route_payment(method: str, amount: int, exclude: list[str] | None = None,
                  rng: random.Random | None = None, weights: Weights | None = None) -> str | None:
    rng = rng or _rng
    table = weights or DEFAULT_WEIGHTS
    entries = dict(table.get(method, table["CARD"]))
    if amount > 1_000_000:
        entries["SWIFTPAY"] = math.floor(entries.get("SWIFTPAY", 0) / 2)
    for g in exclude or []:
        entries.pop(g, None)
    # A weight of 0 means "never pick first" (the gateway still serves as a fallback hop).
    # Express never had zeros; without this filter a roll of exactly 0.0 could pick one.
    pairs = [(g, w) for g, w in entries.items() if w > 0]
    if not pairs:
        return None
    total = sum(w for _, w in pairs)
    r = rng.random() * total
    for gateway, weight in pairs:
        r -= weight
        if r <= 0:
            return gateway
    return pairs[0][0]


# ====================================================================== validation
def parse_weights(raw) -> Weights:
    """
    Validate a weights document from an admin or an agent; returns the ordered form.
    {"CARD": [{"gateway": "RAZORX", "weight": 40}, ...], "UPI": [...], ...}

    Every method must be present and list every gateway exactly once (a policy is explicit
    about all 16 cells), weights are integers 0-100, and each method sums to 100 so a weight
    reads directly as "percent of first attempts". These are the hard limits for anyone;
    the routing-policy agent applies tighter guardrails (step size) before it proposes.
    """
    if not isinstance(raw, dict):
        raise AppError("weights must be an object keyed by payment method", 400)
    methods = {m.value for m in PaymentMethod}
    gateways = {g.value for g in Gateway}
    if set(raw) != methods:
        raise AppError(f"weights must have exactly these methods: {', '.join(sorted(methods))}", 400)
    out: Weights = {}
    for method in (m.value for m in PaymentMethod):
        rows = raw[method]
        if not isinstance(rows, list):
            raise AppError(f"weights.{method} must be a list of {{gateway, weight}}", 400)
        pairs: list[tuple[str, int]] = []
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"gateway", "weight"}:
                raise AppError(f"weights.{method} entries must be {{gateway, weight}}", 400)
            g, w = row["gateway"], row["weight"]
            if g not in gateways:
                raise AppError(f"weights.{method}: unknown gateway {g!r}", 400)
            if isinstance(w, bool) or not isinstance(w, int) or not 0 <= w <= WEIGHT_TOTAL:
                raise AppError(f"weights.{method}.{g}: weight must be an integer 0-{WEIGHT_TOTAL}", 400)
            pairs.append((g, w))
        names = [g for g, _ in pairs]
        if len(names) != len(set(names)) or set(names) != gateways:
            raise AppError(f"weights.{method} must list each gateway exactly once", 400)
        if sum(w for _, w in pairs) != WEIGHT_TOTAL:
            raise AppError(f"weights.{method} must sum to {WEIGHT_TOTAL}", 400)
        out[method] = pairs
    return out


def weights_to_json(weights: Weights) -> dict:
    return {m: [{"gateway": g, "weight": w} for g, w in pairs] for m, pairs in weights.items()}


def weights_from_json(doc: dict) -> Weights:
    return {m: [(r["gateway"], r["weight"]) for r in rows] for m, rows in doc.items()}


def parse_rationale(raw, *, required: bool) -> str | None:
    if raw is None and not required:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_RATIONALE:
        raise AppError(f"rationale is required (1-{MAX_RATIONALE} characters)", 400)
    return raw.strip()


# ====================================================================== active policy (cached)
@dataclass(frozen=True)
class ActivePolicy:
    version: int | None      # None only when no ACTIVE row exists (defaults in use)
    weights: Weights


_cache: tuple[float, ActivePolicy] | None = None


def invalidate_policy_cache() -> None:
    global _cache
    _cache = None


async def active_policy(session: AsyncSession) -> ActivePolicy:
    global _cache
    now = time.monotonic()
    if _cache is not None and _cache[0] > now:
        return _cache[1]
    row = (await session.execute(
        select(RoutingPolicy.version, RoutingPolicy.weights)
        .where(RoutingPolicy.status == RoutingPolicyStatus.ACTIVE))).one_or_none()
    policy = ActivePolicy(row.version, weights_from_json(row.weights)) if row else ActivePolicy(None, DEFAULT_WEIGHTS)
    _cache = (now + POLICY_TTL_S, policy)
    return policy


# ====================================================================== lifecycle
async def get_active_row(session: AsyncSession, *, lock: bool = False) -> RoutingPolicy | None:
    stmt = select(RoutingPolicy).where(RoutingPolicy.status == RoutingPolicyStatus.ACTIVE)
    if lock:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def active_policy_view(session: AsyncSession) -> dict:
    row = await get_active_row(session)
    if row is None:   # never expected: 0004 seeds version 1
        return {"version": None, "status": None, "weights": weights_to_json(DEFAULT_WEIGHTS),
                "rationale": "No active policy in the database: built-in defaults are routing payments."}
    return to_json(row)


async def create_proposal(session: AsyncSession, *, weights: Weights, rationale: str, proposed_by: str,
                          agent_key_id: str | None = None, idempotency_key: str | None = None) -> RoutingPolicy:
    active = await get_active_row(session)
    proposal = RoutingPolicy(status=RoutingPolicyStatus.PROPOSED, weights=weights_to_json(weights),
                             rationale=rationale, based_on_version=active.version if active else None,
                             proposed_by=proposed_by, agent_key_id=agent_key_id, idempotency_key=idempotency_key)
    session.add(proposal)
    return proposal


async def _activate(session: AsyncSession, row: RoutingPolicy, current: RoutingPolicy | None) -> None:
    """Caller holds the lock on `current`. Supersede it, then make `row` the next version."""
    now = utcnow_ms()
    if current is not None:
        current.status = RoutingPolicyStatus.SUPERSEDED
        await session.flush()   # free the one-ACTIVE slot before claiming it
    top = await session.scalar(select(func.max(RoutingPolicy.version)))
    row.version = (top or 0) + 1
    row.status = RoutingPolicyStatus.ACTIVE
    row.activated_at = now


async def approve(session: AsyncSession, *, policy_id: str, decided_by: str, note: str | None) -> RoutingPolicy:
    """
    Lock order: the ACTIVE row first, then the proposal. Two concurrent approvals queue on
    the ACTIVE row; the second then sees a new active version and is refused as stale.
    """
    current = await get_active_row(session, lock=True)
    proposal = await session.scalar(select(RoutingPolicy).where(RoutingPolicy.id == policy_id).with_for_update())
    if proposal is None:
        raise AppError("Routing policy not found", 404)
    if proposal.status != RoutingPolicyStatus.PROPOSED:
        raise AppError(f"Routing policy is already {proposal.status.value}", 409)
    current_version = current.version if current else None
    if proposal.based_on_version != current_version:
        raise AppError(f"Proposal was written against version {proposal.based_on_version}, but version "
                       f"{current_version} is active now. Review the current weights and propose again.", 409)
    await _activate(session, proposal, current)
    proposal.decided_by, proposal.decided_at, proposal.decision_note = decided_by, utcnow_ms(), note
    await session.commit()
    invalidate_policy_cache()
    return proposal


async def reject(session: AsyncSession, *, policy_id: str, decided_by: str, note: str | None) -> RoutingPolicy:
    row = await session.scalar(
        update(RoutingPolicy)
        .where(RoutingPolicy.id == policy_id, RoutingPolicy.status == RoutingPolicyStatus.PROPOSED)
        .values(status=RoutingPolicyStatus.REJECTED, decided_by=decided_by, decided_at=utcnow_ms(),
                decision_note=note)
        .returning(RoutingPolicy))
    if row is None:
        existing = await session.get(RoutingPolicy, policy_id)
        if existing is None:
            raise AppError("Routing policy not found", 404)
        raise AppError(f"Routing policy is already {existing.status.value}", 409)
    await session.commit()
    return row


async def restore(session: AsyncSession, *, policy_id: str, decided_by: str, note: str | None) -> RoutingPolicy:
    """
    Rollback without rewriting history: copy an earlier version's weights into a NEW
    version and activate it. The audit trail reads v3 -> v4 (restores v2), never v3 -> v2.
    """
    current = await get_active_row(session, lock=True)
    source = await session.get(RoutingPolicy, policy_id)
    if source is None:
        raise AppError("Routing policy not found", 404)
    if source.version is None:
        raise AppError("Only a version that was active can be restored", 409)
    if current is not None and current.id == source.id:
        raise AppError(f"Version {source.version} is already active", 409)
    row = RoutingPolicy(weights=source.weights, rationale=f"Restored version {source.version}.",
                        based_on_version=current.version if current else None, proposed_by=decided_by,
                        restored_from=source.id, decided_by=decided_by, decided_at=utcnow_ms(),
                        decision_note=note)
    session.add(row)
    await _activate(session, row, current)
    await session.commit()
    invalidate_policy_cache()
    return row


# ====================================================================== stats
MAX_WINDOW_MIN = 7 * 24 * 60


async def gateway_stats(session: AsyncSession, window_minutes: int) -> dict:
    """
    Per gateway x method over a recent window, from the transactions themselves (gateway_stats
    is cumulative and stores the LAST latency, so it can't answer "how is RazorX doing now?").
    Includes all 16 cells, with zero attempts where there was no traffic, plus the weight the
    active policy gives each cell: everything the routing agent needs in one call.
    """
    since = utcnow_ms() - timedelta(minutes=window_minutes)
    settled = Transaction.status.in_([TransactionStatus.SUCCESS, TransactionStatus.FAILED])
    ok = Transaction.status == TransactionStatus.SUCCESS
    rows = (await session.execute(
        select(Transaction.gateway, PaymentIntent.method,
               func.count().label("attempts"),
               func.count().filter(ok).label("successes"),
               func.percentile_cont(0.5).within_group(Transaction.latency_ms).label("p50"),
               func.percentile_cont(0.95).within_group(Transaction.latency_ms).label("p95"))
        .join(PaymentIntent, PaymentIntent.id == Transaction.intent_id)
        .where(settled, Transaction.created_at >= since)
        .group_by(Transaction.gateway, PaymentIntent.method))).all()
    by_cell = {(r.gateway.value, r.method.value): r for r in rows}

    policy = await active_policy(session)
    cells = []
    for method in (m.value for m in PaymentMethod):
        weights = dict(policy.weights.get(method, []))
        for gateway in FALLBACK_ORDER_BASE:
            r = by_cell.get((gateway, method))
            attempts = r.attempts if r else 0
            successes = r.successes if r else 0
            cells.append({
                "gateway": gateway, "method": method, "weight": weights.get(gateway, 0),
                "attempts": attempts, "successes": successes, "failures": attempts - successes,
                "successRate": round(successes / attempts, 4) if attempts else None,
                "p50LatencyMs": round(r.p50) if r and r.p50 is not None else None,
                "p95LatencyMs": round(r.p95) if r and r.p95 is not None else None,
            })
    return {"windowMinutes": window_minutes, "since": since.isoformat(timespec="milliseconds") + "Z",
            "policyVersion": policy.version, "cells": cells}


def parse_window(raw: str | None, default: int = 60) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= MAX_WINDOW_MIN:
        raise AppError(f"windowMinutes must be an integer 1-{MAX_WINDOW_MIN}", 400)
    return value
