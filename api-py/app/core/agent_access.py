"""
Access control for AI agents (the MCP server's backend). Every agent call goes through
`agent_call(...)`, which does, in order:

  1. authenticate the agent key   (401 DENIED: missing / malformed / unknown / revoked key,
                                   inactive merchant)
  2. check the tool's scope       (403 DENIED: key lacks the scope)
  3. rate-limit per key           (429 DENIED)
  4. run the tool                 (SUCCESS, or ERROR with the status the tool failed with)
  5. write ONE audit row for the call, whatever happened above

Enforcement lives here, in the API, not in the MCP server. The MCP server is a transport:
if someone skips it and calls /v1/agent with a stolen key, they meet the same scopes,
limits, idempotency, approval step and audit log.

Key format:  npk_<12 hex prefix>_<43 char secret>
  * the prefix is public and indexed, so lookup is one unique-index read;
  * only SHA-256(full key) is stored. Keys are 256-bit random, so a fast hash is the
    right tool here (bcrypt is for low-entropy passwords) and keeps auth off the CPU;
  * comparison is constant-time (hmac.compare_digest).
"""
import hashlib
import hmac
import secrets
import sys
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import new_session
from app.core.errors import AppError
from app.core.http import RawError
from app.core.observability import _now_iso, log_json
from app.core.rate_limit import hit
from app.db.enums import AgentAuditOutcome
from app.db.models import AgentAuditLog, AgentKey, Merchant, utcnow_ms

# ------------------------------------------------------------------ scopes
PAYMENTS_WRITE = "payments:write"     # create_payment
PAYMENTS_READ = "payments:read"       # check_payment_status
REFUNDS_REQUEST = "refunds:request"   # request_refund (a human still has to approve)
LEDGER_READ = "ledger:read"           # query_ledger
ROUTING_READ = "routing:read"         # get_routing_policy, get_routing_stats    (ADMIN keys only)
ROUTING_PROPOSE = "routing:propose"   # propose_routing_policy (a human approves) (ADMIN keys only)
FRAUD_FLAG = "fraud:flag"             # flag_transaction: FraudRadar posts anomalies  (ADMIN keys only)
ALL_SCOPES = (PAYMENTS_WRITE, PAYMENTS_READ, REFUNDS_REQUEST, LEDGER_READ, ROUTING_READ, ROUTING_PROPOSE,
              FRAUD_FLAG)
# Routing is platform-wide, not per merchant, so only an ADMIN can mint a key that touches it.
# Same for fraud flags: a detector sees every merchant's transactions.
ADMIN_ONLY_SCOPES = frozenset({ROUTING_READ, ROUTING_PROPOSE, FRAUD_FLAG})

# Agents get their own budgets, keyed per agent key (not per merchant), so one runaway
# agent can't exhaust the merchant's dashboard/API limits or another agent's.
AGENT_TIERS = {"write": {"limit": 30, "window_ms": 60_000}, "read": {"limit": 120, "window_ms": 60_000}}

KEY_PREFIX = "npk_"


# ------------------------------------------------------------------ keys
def generate_key() -> tuple[str, str, str]:
    """-> (plaintext key shown once, public prefix, sha256 hex to store)."""
    prefix = secrets.token_hex(6)
    plaintext = f"{KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return plaintext, prefix, hash_key(plaintext)


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def parse_prefix(plaintext: str) -> str | None:
    """The public prefix of a well-formed key, else None."""
    if not plaintext.startswith(KEY_PREFIX):
        return None
    prefix, sep, secret = plaintext[len(KEY_PREFIX):].partition("_")
    if not sep or len(prefix) != 12 or not secret or any(c not in "0123456789abcdef" for c in prefix):
        return None
    return prefix


@dataclass(frozen=True)
class AgentPrincipal:
    key_id: str
    key_prefix: str
    name: str
    merchant_id: str
    scopes: frozenset[str]


# ------------------------------------------------------------------ audit args
def redact_metadata(args: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    Merchant `metadata` is free-form and often holds customer PII (emails, phone numbers).
    The audit log keeps WHICH keys were sent, not their values; everything else in a tool's
    arguments (amounts, ids, method, reason) is what an auditor actually needs.
    """
    if args is None:
        return None
    out = dict(args)
    meta = out.get("metadata")
    if isinstance(meta, dict):
        out["metadata"] = {"_redacted_keys": sorted(str(k) for k in meta)}
    elif meta is not None:
        out["metadata"] = {"_redacted": type(meta).__name__}
    return out


# ------------------------------------------------------------------ the call wrapper
@dataclass
class AgentCall:
    request: Request
    session: AsyncSession
    tool: str
    scope: str | None
    tier: str
    principal: AgentPrincipal | None = None
    key_prefix: str | None = None
    args: dict[str, Any] | None = None
    idempotency_key: str | None = None
    status: int = 200
    # Set when a REAL key is presented but refused (wrong secret, revoked): the denial is
    # then filed under that key's merchant, who should see that someone is trying it.
    _refused_key: AgentKey | None = None
    _started: float = field(default_factory=time.perf_counter)
    _audited: bool = False

    # ---- enter: auth -> scope -> rate limit. Denials are audited HERE, because an
    # exception in __aenter__ means __aexit__ never runs.
    async def __aenter__(self) -> "AgentCall":
        try:
            self.principal = await self._authenticate()
            if self.scope is not None and self.scope not in self.principal.scopes:
                raise RawError(403, f"Agent key lacks scope '{self.scope}'")
            cfg = AGENT_TIERS[self.tier]
            await hit(self.request, f"ratelimit:agent:{self.tier}:{self.principal.key_id}",
                      limit=cfg["limit"], window_ms=cfg["window_ms"])
        except RawError as exc:
            await self._audit(AgentAuditOutcome.DENIED, exc.status, exc.message)
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc is None:
            await self._audit(AgentAuditOutcome.SUCCESS, self.status, None)
        elif isinstance(exc, (AppError, RawError)):
            await self._audit(AgentAuditOutcome.ERROR, exc.status, exc.message)
        else:
            await self._audit(AgentAuditOutcome.ERROR, 500, f"{type(exc).__name__}: {exc}")
        return False   # never swallow: the normal error handlers build the response

    async def _authenticate(self) -> AgentPrincipal:
        header = self.request.headers.get("authorization") or ""
        if not header.startswith("Bearer "):
            raise RawError(401, "Agent key missing")
        plaintext = header[len("Bearer "):].strip()
        prefix = parse_prefix(plaintext)
        if prefix is None:
            raise RawError(401, "Invalid agent key")
        self.key_prefix = prefix

        row = (await self.session.execute(
            select(AgentKey, Merchant.is_active)
            .join(Merchant, Merchant.id == AgentKey.merchant_id)
            .where(AgentKey.key_prefix == prefix)
        )).one_or_none()
        # Same message for "no such prefix" and "wrong secret": don't confirm prefixes exist.
        if row is None:
            raise RawError(401, "Invalid agent key")
        key, merchant_active = row.AgentKey, row.is_active
        if not hmac.compare_digest(key.key_hash, hash_key(plaintext)):
            self._refused_key = key
            raise RawError(401, "Invalid agent key")
        if key.revoked_at is not None:
            self._refused_key = key
            raise RawError(401, "Agent key revoked")
        if not merchant_active:
            self._refused_key = key
            raise RawError(401, "Merchant not found or inactive")

        self.request.state.merchant = SimpleNamespace(id=key.merchant_id)  # for the access log
        return AgentPrincipal(key_id=key.id, key_prefix=key.key_prefix, name=key.name,
                              merchant_id=key.merchant_id, scopes=frozenset(key.scopes))

    async def _audit(self, outcome: AgentAuditOutcome, status: int, error: str | None) -> None:
        """
        Own session and transaction: the tool's transaction may have rolled back, and the
        audit row must still land. Best effort by necessity (the money may already have
        moved), so a failure here is logged loudly rather than turned into a 500.
        """
        if self._audited:
            return
        self._audited = True
        # Give the request's connection back BEFORE taking one for the audit write. Holding
        # both deadlocks under load: N concurrent calls fill the pool (N = pool size) and
        # each waits forever for a second connection (found by the concurrent-retry test).
        # Every tool commits its own writes, so closing here only ends read transactions
        # (or rolls back a tool that failed, which is what should happen anyway).
        await self.session.close()
        p = self.principal
        refused = self._refused_key
        row = AgentAuditLog(
            merchant_id=p.merchant_id if p else (refused.merchant_id if refused else None),
            agent_key_id=p.key_id if p else (refused.id if refused else None),
            key_prefix=p.key_prefix if p else self.key_prefix,
            tool=self.tool, scope=self.scope, args=redact_metadata(self.args), outcome=outcome,
            http_status=status, error=error, idempotency_key=self.idempotency_key,
            duration_ms=round((time.perf_counter() - self._started) * 1000),
            request_id=getattr(self.request.state, "request_id", None),
        )
        try:
            async with new_session() as s:
                s.add(row)
                if p is not None:
                    await s.execute(update(AgentKey).where(AgentKey.id == p.key_id)
                                    .values(last_used_at=utcnow_ms()))
                await s.commit()
        except Exception as exc:  # pragma: no cover - exercised only when the DB is failing
            log_json({"level": "error", "message": "agent_audit_write_failed", "tool": self.tool,
                      "outcome": outcome.value, "status": status, "error": str(exc),
                      "requestId": row.request_id, "service": "api-py", "timestamp": _now_iso()},
                     stream=sys.stderr)


def agent_call(request: Request, session: AsyncSession, *, tool: str, scope: str | None,
               tier: str = "read") -> AgentCall:
    return AgentCall(request=request, session=session, tool=tool, scope=scope, tier=tier)
