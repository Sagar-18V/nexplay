"""
The MCP layer in isolation: a fake NexPay API (httpx.MockTransport) records every request,
so these tests pin what the server SENDS and how it reports failures. No network.
"""
import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from nexpay_mcp.client import NexPayAgentClient
from nexpay_mcp.server import build_server

ALL = {"payments:write", "payments:read", "refunds:request", "ledger:read"}


class FakeNexPay:
    def __init__(self, status=200, body=None):
        self.requests: list[httpx.Request] = []
        self.status = status
        self.body = body if body is not None else {"success": True, "data": {"ok": True}}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


def server_with(fake: FakeNexPay, scopes=ALL):
    client = NexPayAgentClient("http://nexpay.test", "npk_0123456789ab_secret",
                               transport=httpx.MockTransport(fake.handler))
    return build_server(client, set(scopes))


def call(server, tool, args):
    return asyncio.run(server.call_tool(tool, args))


def tool_names(server):
    return {t.name for t in asyncio.run(server.list_tools())}


@pytest.mark.parametrize("scopes,expected", [
    (ALL, {"create_payment", "check_payment_status", "request_refund", "query_ledger"}),
    ({"payments:read"}, {"check_payment_status"}),
    ({"payments:read", "ledger:read"}, {"check_payment_status", "query_ledger"}),
    (set(), set()),
])
def test_only_tools_the_key_may_use_are_listed(scopes, expected):
    assert tool_names(server_with(FakeNexPay(), scopes)) == expected


def test_create_payment_forwards_the_agents_idempotency_key_and_body():
    fake = FakeNexPay()
    call(server_with(fake), "create_payment", {"amount_paise": 49900, "method": "UPI",
                                               "idempotency_key": "order-1042-pay", "metadata": {"order": "1042"}})
    (req,) = fake.requests
    assert (req.method, req.url.path) == ("POST", "/v1/agent/payments")
    assert req.headers["Idempotency-Key"] == "order-1042-pay"
    assert req.headers["Authorization"] == "Bearer npk_0123456789ab_secret"
    assert json.loads(req.content) == {"amount": 49900, "method": "UPI", "currency": "INR",
                                       "metadata": {"order": "1042"}}


def test_the_server_never_invents_an_idempotency_key():
    """A key minted per call would differ on every retry: the double charge it exists to stop."""
    with pytest.raises(ToolError):
        call(server_with(FakeNexPay()), "create_payment", {"amount_paise": 100, "method": "UPI"})
    with pytest.raises(ToolError):
        call(server_with(FakeNexPay()), "request_refund",
             {"transaction_id": "t", "amount_paise": 100, "reason": "damaged"})


@pytest.mark.parametrize("args", [
    {"amount_paise": 0, "method": "UPI", "idempotency_key": "k" * 8},
    {"amount_paise": 10.5, "method": "UPI", "idempotency_key": "k" * 8},
    {"amount_paise": 100, "method": "CHEQUE", "idempotency_key": "k" * 8},
    {"amount_paise": 100, "method": "UPI", "idempotency_key": "short"},
])
def test_bad_arguments_are_refused_before_reaching_nexpay(args):
    fake = FakeNexPay()
    with pytest.raises(ToolError):
        call(server_with(fake), "create_payment", args)
    assert fake.requests == []


def test_request_refund_maps_to_the_agent_refund_endpoint():
    fake = FakeNexPay()
    call(server_with(fake), "request_refund", {"transaction_id": "txn-1", "amount_paise": 2000,
                                               "reason": "damaged in transit", "idempotency_key": "rf-order-1042"})
    (req,) = fake.requests
    assert (req.method, req.url.path, req.headers["Idempotency-Key"]) == ("POST", "/v1/agent/refunds", "rf-order-1042")
    assert json.loads(req.content) == {"transactionId": "txn-1", "amount": 2000, "reason": "damaged in transit"}


def test_intent_id_cannot_walk_to_another_endpoint():
    fake = FakeNexPay()
    call(server_with(fake), "check_payment_status", {"intent_id": "../ledger"})
    assert fake.requests[0].url.raw_path == b"/v1/agent/payments/..%2Fledger"


def test_query_ledger_sends_only_the_filters_given():
    fake = FakeNexPay()
    call(server_with(fake), "query_ledger", {"intent_id": "i-1", "date_from": "2026-12-01"})
    assert dict(fake.requests[0].url.params) == {"intentId": "i-1", "from": "2026-12-01", "limit": "50"}
    with pytest.raises(ToolError):
        call(server_with(fake), "query_ledger", {"date_from": "yesterday"})


@pytest.mark.parametrize("status,message,hint", [
    (403, "Agent key lacks scope 'payments:write'", "doesn't have permission"),
    (401, "Agent key revoked", "invalid or revoked"),
    (422, "Refund exceeds refundable amount", ""),
])
def test_api_errors_become_tool_errors_with_the_reason(status, message, hint):
    fake = FakeNexPay(status=status, body={"success": False, "message": message})
    with pytest.raises(ToolError) as e:
        call(server_with(fake), "check_payment_status", {"intent_id": "i-1"})
    assert f"NexPay error {status}: {message}" in str(e.value) and hint in str(e.value)


def test_unreachable_api_says_retrying_with_the_same_key_is_safe():
    def boom(request):
        raise httpx.ConnectError("refused", request=request)
    client = NexPayAgentClient("http://nexpay.test", "npk_0123456789ab_x", transport=httpx.MockTransport(boom))
    with pytest.raises(ToolError, match="SAME idempotency key"):
        call(build_server(client, ALL), "create_payment",
             {"amount_paise": 100, "method": "UPI", "idempotency_key": "order-9-pay"})


# ---------------------------------------------------------------- routing tools
ROUTING = {"routing:read", "routing:propose"}
WEIGHTS = {m: [{"gateway": g, "weight": 25} for g in ("RAZORX", "STRIPEIN", "PAYFLOW", "SWIFTPAY")]
           for m in ("CARD", "UPI", "NET_BANKING", "WALLET")}


def test_routing_tools_follow_scopes():
    assert tool_names(server_with(FakeNexPay(), {"routing:read"})) == {"get_routing_policy", "get_routing_stats"}
    assert tool_names(server_with(FakeNexPay(), ROUTING)) == {
        "get_routing_policy", "get_routing_stats", "propose_routing_policy"}


def test_routing_reads_hit_the_agent_api():
    fake = FakeNexPay()
    server = server_with(fake, ROUTING)
    call(server, "get_routing_policy", {})
    call(server, "get_routing_stats", {"window_minutes": 30})
    assert [(r.method, r.url.path) for r in fake.requests] == [
        ("GET", "/v1/agent/routing/policy"), ("GET", "/v1/agent/routing/stats")]
    assert fake.requests[1].url.params["windowMinutes"] == "30"


def test_propose_forwards_weights_rationale_and_key():
    fake = FakeNexPay()
    call(server_with(fake, ROUTING), "propose_routing_policy",
         {"weights": WEIGHTS, "rationale": "PayFlow is healthier this hour", "idempotency_key": "routing-run-0001"})
    (req,) = fake.requests
    assert (req.method, req.url.path) == ("POST", "/v1/agent/routing/proposals")
    assert req.headers["Idempotency-Key"] == "routing-run-0001"
    assert json.loads(req.content) == {"weights": WEIGHTS, "rationale": "PayFlow is healthier this hour"}


@pytest.mark.parametrize("weights", [
    {"CARD": [{"gateway": "NOPE", "weight": 10}]},
    {"CARD": [{"gateway": "RAZORX", "weight": 101}]},
    {"CHEQUE": []},
])
def test_propose_rejects_malformed_weights_before_reaching_nexpay(weights):
    fake = FakeNexPay()
    with pytest.raises(ToolError):
        call(server_with(fake, ROUTING), "propose_routing_policy",
             {"weights": weights, "rationale": "x" * 20, "idempotency_key": "k" * 8})
    assert fake.requests == []
