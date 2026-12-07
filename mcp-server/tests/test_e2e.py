"""
End to end: a real MCP client spawns `nexpay-mcp` over stdio, against a running NexPay.
Skipped unless both are set (the key needs all four scopes):

    NEXPAY_E2E_API_URL=http://localhost:8080 NEXPAY_E2E_AGENT_KEY=npk_... pytest tests/test_e2e.py
"""
import asyncio
import json
import os
import sys
import uuid

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

API = os.getenv("NEXPAY_E2E_API_URL")
KEY = os.getenv("NEXPAY_E2E_AGENT_KEY")
pytestmark = pytest.mark.skipif(not (API and KEY), reason="NEXPAY_E2E_API_URL / NEXPAY_E2E_AGENT_KEY not set")


async def _session_run(fn):
    params = StdioServerParameters(command=sys.executable, args=["-m", "nexpay_mcp.server"],
                                   env={**os.environ, "NEXPAY_API_URL": API, "NEXPAY_AGENT_KEY": KEY})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return await fn(session)


def _data(result):
    assert not result.isError, result.content
    return result.structuredContent or json.loads(result.content[0].text)


def test_agent_flow_over_mcp():
    async def flow(s: ClientSession):
        tools = {t.name for t in (await s.list_tools()).tools}
        assert tools == {"create_payment", "check_payment_status", "request_refund", "query_ledger"}

        idem = f"e2e-{uuid.uuid4().hex[:10]}"
        for attempt in range(8):                      # mock gateways fail at random
            paid = _data(await s.call_tool("create_payment", {
                "amount_paise": 49900, "method": "UPI", "idempotency_key": f"{idem}-{attempt}"}))
            if paid["status"] == "SUCCESS":
                break
        assert paid["status"] == "SUCCESS"

        retry = _data(await s.call_tool("create_payment", {
            "amount_paise": 49900, "method": "UPI", "idempotency_key": f"{idem}-{attempt}"}))
        assert retry["replayed"] is True and retry["id"] == paid["id"]

        status = _data(await s.call_tool("check_payment_status", {"intent_id": paid["id"]}))
        txn = next(t["id"] for t in status["transactions"] if t["status"] == "SUCCESS")

        ledger = _data(await s.call_tool("query_ledger", {"intent_id": paid["id"]}))
        assert ledger["summary"]["balanced"] and ledger["summary"]["totalDebits"] == 49900

        req = _data(await s.call_tool("request_refund", {
            "transaction_id": txn, "amount_paise": 10000, "reason": "e2e: damaged item",
            "idempotency_key": f"{idem}-refund"}))
        assert req["status"] == "PENDING" and req["refundId"] is None

        too_much = await s.call_tool("request_refund", {
            "transaction_id": txn, "amount_paise": 49900, "reason": "e2e: too much",
            "idempotency_key": f"{idem}-refund-2"})
        assert too_much.isError and "422" in too_much.content[0].text
        return req

    asyncio.run(_session_run(flow))
