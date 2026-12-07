"""
Thin async client for NexPay's agent API (/v1/agent/*).

Deliberately dumb: no retries, no key generation, no business rules. Everything that
matters (scopes, idempotency, approvals, audit) is enforced by the API, so this client
can't weaken it. In particular it never invents an Idempotency-Key: a key generated here
would be different on every retry, which is exactly the double-charge idempotency keys
exist to prevent. The agent supplies it and reuses it.
"""
from typing import Any
from urllib.parse import quote

import httpx


class NexPayError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


class NexPayAgentClient:
    def __init__(self, base_url: str, agent_key: str, *, timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {agent_key}", "User-Agent": "nexpay-mcp/0.1"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, *, idempotency_key: str | None = None,
                    json: dict | None = None, params: dict | None = None) -> dict[str, Any]:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        try:
            r = await self._http.request(method, path, json=json, params=params, headers=headers)
        except httpx.HTTPError as exc:
            # Connection-level failure: the request may or may not have reached NexPay.
            raise NexPayError(503, f"NexPay API unreachable ({type(exc).__name__}). For writes, "
                                   "retry with the SAME idempotency key: it is safe.") from exc
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400 or not body.get("success", False):
            raise NexPayError(r.status_code, body.get("message") or r.reason_phrase or "request failed")
        return body["data"]

    async def me(self) -> dict[str, Any]:
        return await self._call("GET", "/v1/agent/me")

    async def create_payment(self, *, amount: int, method: str, currency: str, metadata: dict | None,
                             idempotency_key: str) -> dict[str, Any]:
        payload: dict[str, Any] = {"amount": amount, "method": method, "currency": currency}
        if metadata is not None:
            payload["metadata"] = metadata
        return await self._call("POST", "/v1/agent/payments", json=payload, idempotency_key=idempotency_key)

    async def get_payment(self, intent_id: str) -> dict[str, Any]:
        # quote(safe=""): an id like "../ledger" must stay ONE path segment, not walk the API.
        return await self._call("GET", f"/v1/agent/payments/{quote(intent_id, safe='')}")

    async def request_refund(self, *, transaction_id: str, amount: int, reason: str,
                             idempotency_key: str) -> dict[str, Any]:
        return await self._call("POST", "/v1/agent/refunds", idempotency_key=idempotency_key,
                                json={"transactionId": transaction_id, "amount": amount, "reason": reason})

    async def query_ledger(self, **filters: Any) -> dict[str, Any]:
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._call("GET", "/v1/agent/ledger", params=params)

    async def get_routing_policy(self) -> dict[str, Any]:
        return await self._call("GET", "/v1/agent/routing/policy")

    async def get_routing_stats(self, window_minutes: int) -> dict[str, Any]:
        return await self._call("GET", "/v1/agent/routing/stats", params={"windowMinutes": window_minutes})

    async def propose_routing_policy(self, *, weights: dict, rationale: str, idempotency_key: str) -> dict[str, Any]:
        return await self._call("POST", "/v1/agent/routing/proposals", idempotency_key=idempotency_key,
                                json={"weights": weights, "rationale": rationale})
