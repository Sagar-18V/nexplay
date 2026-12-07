"""
NexPay MCP server: four tools over NexPay's agent API.

    create_payment         payments:write   charge a customer (idempotent)
    check_payment_status   payments:read    one payment, its attempts and refunds
    request_refund         refunds:request  ASK for a refund; a human approves it
    query_ledger           ledger:read      double-entry ledger rows + per-account totals

At startup the server asks NexPay which scopes its key has (GET /v1/agent/me) and only
registers those tools: an agent never sees a tool it isn't allowed to call. That is a
convenience, not the security boundary; the API enforces scopes on every call anyway.

Run (stdio, for Claude Desktop / Claude Code / any MCP client):
    NEXPAY_API_URL=http://localhost:8080 NEXPAY_AGENT_KEY=npk_... nexpay-mcp
Run (Streamable HTTP):
    nexpay-mcp --transport streamable-http --host 0.0.0.0 --port 8765
"""
import argparse
import asyncio
import os
import sys
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from nexpay_mcp.client import NexPayAgentClient, NexPayError

INSTRUCTIONS = """\
NexPay payment tools. Amounts are integers in paise (INR minor units): ₹499.00 = 49900.

Idempotency keys (create_payment, request_refund):
  * use a NEW key for each distinct payment or refund you intend (e.g. "order-1042-pay");
  * if a call fails or times out, retry with the SAME key. NexPay returns the original
    result instead of acting twice, so retrying can never double-charge or double-refund.

Refunds are never automatic: request_refund records a request that a human must approve.
Tell the user it is pending. To see the decision later, call request_refund again with the
same idempotency key, or check_payment_status on the payment.
"""

PaymentMethod = Literal["CARD", "UPI", "NET_BANKING", "WALLET"]
Paise = Annotated[int, Field(gt=0, le=2_147_483_647, description="Amount in paise (₹1 = 100).")]
IdemKey = Annotated[str, Field(
    min_length=8, max_length=255,
    description="Unique per intended action; reuse the same value when retrying that action.")]
Day = Annotated[str | None, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="UTC date, YYYY-MM-DD.")]


def _fail(exc: NexPayError) -> ToolError:
    hints = {
        401: " The agent key is invalid or revoked; ask the merchant for a new key.",
        403: " This key doesn't have permission for that.",
        429: " Rate limited; wait a minute before retrying.",
    }
    return ToolError(f"NexPay error {exc.status}: {exc.message}.{hints.get(exc.status, '')}")


def build_server(client: NexPayAgentClient, scopes: set[str], **settings: Any) -> FastMCP:
    mcp = FastMCP("nexpay", instructions=INSTRUCTIONS, **settings)

    if "payments:write" in scopes:
        @mcp.tool(annotations=ToolAnnotations(title="Create payment", readOnlyHint=False,
                                              destructiveHint=False, idempotentHint=True, openWorldHint=True))
        async def create_payment(amount_paise: Paise, method: PaymentMethod, idempotency_key: IdemKey,
                                 currency: str = "INR", metadata: dict[str, Any] | None = None) -> dict[str, Any]:
            """Charge a customer. Routes to the best gateway and falls back to others if it fails.

            Returns the payment intent: `status` SUCCESS or FAILED, every gateway attempt in
            `transactions` (the successful one has the id you need for refunds), and `replayed`
            = true when this idempotency key was already used (nothing was charged again).
            """
            try:
                return await client.create_payment(amount=amount_paise, method=method, currency=currency,
                                                   metadata=metadata, idempotency_key=idempotency_key)
            except NexPayError as exc:
                raise _fail(exc) from None

    if "payments:read" in scopes:
        @mcp.tool(annotations=ToolAnnotations(title="Check payment status", readOnlyHint=True, openWorldHint=True))
        async def check_payment_status(intent_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict[str, Any]:
            """Look up one payment by its intent id: status, gateway attempts, refunds made, and
            refund requests still waiting for approval."""
            try:
                return await client.get_payment(intent_id)
            except NexPayError as exc:
                raise _fail(exc) from None

    if "refunds:request" in scopes:
        @mcp.tool(annotations=ToolAnnotations(title="Request refund", readOnlyHint=False,
                                              destructiveHint=False, idempotentHint=True, openWorldHint=True))
        async def request_refund(transaction_id: Annotated[str, Field(min_length=1, max_length=64)],
                                 amount_paise: Paise,
                                 reason: Annotated[str, Field(min_length=3, max_length=500)],
                                 idempotency_key: IdemKey) -> dict[str, Any]:
            """Ask for a (full or partial) refund of a successful transaction. This does NOT move
            money: it creates a request a human must approve. `status` is PENDING, APPROVED (then
            `refundId` is set) or REJECTED. Fails if the amount exceeds what is left to refund,
            counting other pending requests."""
            try:
                return await client.request_refund(transaction_id=transaction_id, amount=amount_paise,
                                                   reason=reason, idempotency_key=idempotency_key)
            except NexPayError as exc:
                raise _fail(exc) from None

    if "ledger:read" in scopes:
        @mcp.tool(annotations=ToolAnnotations(title="Query ledger", readOnlyHint=True, openWorldHint=True))
        async def query_ledger(intent_id: str | None = None, transaction_id: str | None = None,
                               date_from: Day = None, date_to: Day = None,
                               limit: Annotated[int, Field(ge=1, le=200)] = 50) -> dict[str, Any]:
            """Read the double-entry ledger, filtered by payment, transaction and/or date range.

            `entries` are the newest rows (up to `limit`); `summary` totals the WHOLE filter per
            account (CUSTOMER_RECEIVABLE, MERCHANT_PAYABLE, PLATFORM_REVENUE) and says whether
            debits equal credits (`balanced`)."""
            try:
                return await client.query_ledger(intentId=intent_id, transactionId=transaction_id,
                                                 **{"from": date_from, "to": date_to}, limit=limit)
            except NexPayError as exc:
                raise _fail(exc) from None

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="nexpay-mcp", description=__doc__.split("\n\n")[0])
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    base_url = os.environ.get("NEXPAY_API_URL", "http://localhost:8080")
    agent_key = os.environ.get("NEXPAY_AGENT_KEY")
    if not agent_key:
        sys.exit("NEXPAY_AGENT_KEY is not set. Create one with POST /v1/agent-keys (merchant login).")

    # stdout belongs to the MCP protocol in stdio mode: diagnostics go to stderr only.
    async def scopes_for_key() -> set[str]:
        probe = NexPayAgentClient(base_url, agent_key)
        try:
            return set((await probe.me())["scopes"])
        finally:
            await probe.aclose()

    try:
        scopes = asyncio.run(scopes_for_key())
    except NexPayError as exc:
        sys.exit(f"nexpay-mcp: cannot start, NexPay rejected the key or is unreachable ({exc}).")
    print(f"nexpay-mcp: {base_url}, scopes: {', '.join(sorted(scopes))}", file=sys.stderr)

    client = NexPayAgentClient(base_url, agent_key)
    server = build_server(client, scopes, host=args.host, port=args.port)
    server.run(transport=args.transport)


if __name__ == "__main__":
    main()
