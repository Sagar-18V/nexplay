"""
NexPay clients for the AI service.

NexPayAgent   the service's own identity: an agent key (routing:read, routing:propose) used for
              the agent tools. Reads are cached briefly (policy 10 s, stats 30 s by window), so
              a burst of runs or copilot questions doesn't hammer the Payments API.
verify_admin  the CALLER's identity: a dashboard JWT is checked against /v1/auth/me (cached
              60 s by token hash) and must belong to an ADMIN. The AI service holds no JWT
              secret of its own and can't mint or verify tokens offline.
"""
import hashlib
from typing import Any

import httpx

from app.cache import Cache


class NexPayError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


async def _data(r: httpx.Response) -> Any:
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400 or not body.get("success", False):
        raise NexPayError(r.status_code, body.get("message") or r.reason_phrase or "request failed")
    return body["data"]


class NexPayAgent:
    def __init__(self, base_url: str, agent_key: str | None, cache: Cache, *, policy_ttl_s: int, stats_ttl_s: int,
                 auth_ttl_s: int = 60, transport: httpx.AsyncBaseTransport | None = None):
        self.cache = cache
        self.policy_ttl_s, self.stats_ttl_s, self.auth_ttl_s = policy_ttl_s, stats_ttl_s, auth_ttl_s
        self.has_key = bool(agent_key)
        headers = {"User-Agent": "nexpay-ai-service/0.1"}
        if agent_key:
            headers["Authorization"] = f"Bearer {agent_key}"
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=30, headers=headers, transport=transport)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kw) -> Any:
        if not self.has_key and path.startswith("/v1/agent/"):
            raise NexPayError(503, "NEXPAY_AGENT_KEY is not set (mint one as an ADMIN with routing:read, routing:propose)")
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise NexPayError(503, f"NexPay API unreachable ({type(exc).__name__})") from exc
        return await _data(r)

    # ---- routing (agent key)
    async def routing_policy(self, *, fresh: bool = False) -> dict:
        if not fresh and (hit := await self.cache.get_json("policy", "active")) is not None:
            return hit
        data = await self._request("GET", "/v1/agent/routing/policy")
        await self.cache.set_json("policy", "active", data, self.policy_ttl_s)
        return data

    async def routing_stats(self, window_minutes: int, *, fresh: bool = False) -> dict:
        key = str(window_minutes)
        if not fresh and (hit := await self.cache.get_json("stats", key)) is not None:
            return hit
        data = await self._request("GET", "/v1/agent/routing/stats", params={"windowMinutes": window_minutes})
        await self.cache.set_json("stats", key, data, self.stats_ttl_s)
        return data

    async def propose_routing(self, *, weights: dict, rationale: str, idempotency_key: str) -> dict:
        return await self._request("POST", "/v1/agent/routing/proposals", json={"weights": weights, "rationale": rationale},
                                   headers={"Idempotency-Key": idempotency_key})

    # ---- caller identity (dashboard JWT)
    async def merchant_for_token(self, token: str) -> dict:
        key = hashlib.sha256(token.encode()).hexdigest()
        if (hit := await self.cache.get_json("auth", key)) is not None:
            return hit
        try:
            r = await self._http.get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise NexPayError(503, f"NexPay API unreachable ({type(exc).__name__})") from exc
        merchant = await _data(r)
        await self.cache.set_json("auth", key, merchant, self.auth_ttl_s)
        return merchant
