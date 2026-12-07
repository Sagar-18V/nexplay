"""
The copilot's tools: read-only calls to the Payments API made WITH THE ASKING MERCHANT'S OWN
TOKEN. The API's tenant isolation therefore applies to the copilot unchanged: it can only ever
see what that merchant could see in the dashboard, and it has no tool that writes anything.

Arguments come from the model, so each tool validates them before any request is made.
Results are cached per (token, request) for COPILOT_DATA_TTL_S seconds: follow-up questions
about the same payment don't re-fetch it.
"""
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from app.cache import Cache, cache_key

ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
STATUSES = ("CREATED", "PROCESSING", "SUCCESS", "FAILED", "REFUNDED", "PARTIALLY_REFUNDED")
MAX_RESULT_CHARS = 6000

TOOLS = {
    "get_payment": "One payment intent by id: status, amount, method, and every gateway attempt with its failure reason.",
    "list_payments": "The merchant's most recent payment intents, optionally filtered by status (e.g. FAILED).",
    "get_metrics": "Dashboard metrics: volumes, success rates, gateway stats, queue health.",
    "get_routing_policy": "The active gateway routing weights per payment method and their version.",
    "get_routing_stats": "Success rate and latency per gateway and method over the last window_minutes.",
    "list_failed_webhooks": "Webhook deliveries that failed after all retries.",
}


class ToolInputError(ValueError):
    pass


@dataclass
class ToolResult:
    tool: str
    args: dict
    ok: bool
    data: Any = None
    error: str | None = None
    cached: bool = False

    def for_prompt(self) -> dict:
        payload = self.data if self.ok else {"error": self.error}
        text = json.dumps(payload, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "... (truncated)"
        return {"tool": self.tool, "args": self.args, "ok": self.ok, "result": text}


def validate(tool: str, args: dict | None) -> tuple[str, dict]:
    """-> (path, params). Raises ToolInputError for anything the model got wrong."""
    args = {k: v for k, v in (args or {}).items() if v is not None}
    if tool == "get_payment":
        intent_id = args.get("intent_id")
        if not isinstance(intent_id, str) or not ID.match(intent_id):
            raise ToolInputError("get_payment needs intent_id (letters, digits, dashes)")
        return f"/v1/payments/intents/{quote(intent_id, safe='')}", {}
    if tool == "list_payments":
        params: dict = {"limit": 10}
        if (status := args.get("status")) is not None:
            if status not in STATUSES:
                raise ToolInputError(f"status must be one of {', '.join(STATUSES)}")
            params["status"] = status
        if (limit := args.get("limit")) is not None:
            if not isinstance(limit, int) or not 1 <= limit <= 20:
                raise ToolInputError("limit must be 1-20")
            params["limit"] = limit
        return "/v1/payments/intents", params
    if tool == "get_metrics":
        return "/v1/metrics", {}
    if tool == "get_routing_policy":
        return "/v1/routing/policy", {}
    if tool == "get_routing_stats":
        window = args.get("window_minutes", 60)
        if not isinstance(window, int) or not 1 <= window <= 1440:
            raise ToolInputError("window_minutes must be 1-1440")
        return "/v1/routing/stats", {"windowMinutes": window}
    if tool == "list_failed_webhooks":
        return "/v1/webhooks/failed", {}
    raise ToolInputError(f"unknown tool {tool!r}")


class MerchantTools:
    def __init__(self, base_url: str, cache: Cache, ttl_s: int, transport: httpx.AsyncBaseTransport | None = None):
        self.cache, self.ttl_s = cache, ttl_s
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=20, transport=transport,
                                       headers={"User-Agent": "nexpay-ai-copilot/0.1"})

    async def aclose(self) -> None:
        await self._http.aclose()

    async def run(self, token: str, tool: str, args: dict | None) -> ToolResult:
        clean = {k: v for k, v in (args or {}).items() if v is not None}
        try:
            path, params = validate(tool, clean)
        except ToolInputError as exc:
            return ToolResult(tool, clean, False, error=str(exc))
        key = cache_key(hashlib.sha256(token.encode()).hexdigest(), path, params)
        if (hit := await self.cache.get_json("data", key)) is not None:
            return ToolResult(tool, clean, True, data=hit, cached=True)
        try:
            r = await self._http.get(path, params=params, headers={"Authorization": f"Bearer {token}"})
            body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            return ToolResult(tool, clean, False, error=f"Payments API unavailable ({type(exc).__name__})")
        if r.status_code >= 400 or not body.get("success", False):
            return ToolResult(tool, clean, False, error=f"{r.status_code}: {body.get('message', 'request failed')}")
        data = body["data"] if "meta" not in body else {"items": body["data"], "meta": body["meta"]}
        await self.cache.set_json("data", key, data, self.ttl_s)
        return ToolResult(tool, clean, True, data=data)
