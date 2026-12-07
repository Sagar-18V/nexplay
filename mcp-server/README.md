# NexPay MCP server

Lets AI agents (Claude, or any MCP client) take payments, check them, ask for refunds and
read the ledger, without handing them a merchant login.

```
Agent ──MCP──▶ nexpay-mcp ──HTTPS, agent key──▶ /v1/agent/*  ──▶ same services as /v1/payments, /v1/refunds
 (Claude)      (stdio or HTTP)                   scopes · rate limit · idempotency · audit log
                                                        │
                                       refund requests ─┴─▶ /v1/agent-approvals ◀── a human (merchant JWT)
```

| Tool | Scope | What it does |
|---|---|---|
| `create_payment` | `payments:write` | Create **and charge** an intent (routing + 3-gateway fallback). Idempotent. |
| `check_payment_status` | `payments:read` | One intent: status, every gateway attempt, refunds, pending refund requests. |
| `request_refund` | `refunds:request` | Record a refund **request**. No money moves until a human approves. Idempotent. |
| `query_ledger` | `ledger:read` | Ledger rows by intent / transaction / date, with per-account totals and a `balanced` check. |

## The five guarantees (all enforced by the API, not this process)

The MCP server is a thin transport (`nexpay_mcp/`, ~230 lines, no business rules). Every
check below lives in `api-py`, so calling `/v1/agent` directly with a stolen key gets you
exactly the same limits.

1. **Scoped keys.** `npk_<prefix>_<secret>`, one per agent, created by the merchant with an
   explicit scope list. Only a SHA-256 of the key is stored; the plaintext is shown once.
   Keys are revoked, never deleted. The server registers only the tools its key's scopes
   allow, so an agent never even sees a tool it can't use.
2. **Idempotent writes.** `create_payment` and `request_refund` require an idempotency key
   **from the agent**. The server never makes one up: a key generated per call would be
   different on every retry, which is the double charge idempotency keys exist to stop.
   Ten concurrent retries of one payment produce one intent and one charge (tested), and a
   retry also finishes a payment whose first call died between "create" and "charge".
3. **Human approval for refunds.** `request_refund` writes a `PENDING` row in
   `refund_approvals` and fires a `refund.approval_requested` webhook. A person approves with
   `POST /v1/agent-approvals/{id}/approve`, which, in **one transaction**, locks the request,
   re-runs the over-refund check under the transaction's row lock, creates the refund and
   marks it `APPROVED`. Six concurrent approvals produce one refund (tested). Agent keys can't
   reach the approval routes at all.
4. **Audit log.** Every agent call, whether allowed, denied (bad key, missing scope, rate
   limit) or failed, is one row in `agent_audit_log`: tool, scope, arguments, outcome, HTTP
   status, error, idempotency key, duration, request id. Metadata *values* are redacted
   (customer PII), only their keys are kept. A Postgres trigger rejects `UPDATE` and `DELETE`.
   An attempt with a real key prefix but the wrong secret is filed under that merchant.
5. **Per-key rate limits.** 30 writes / 120 reads per minute per key, separate from the
   merchant's own budget, so one runaway agent can't lock the merchant out.

## Run it

```bash
# 1. stack up (from the repo root)
docker compose up -d --build

# 2. as the merchant, create a key for the agent (plaintext is returned ONCE)
TOKEN=$(curl -s localhost:8080/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"you@example.com","password":"..."}' | jq -r .data.accessToken)
curl -s localhost:8080/v1/agent-keys -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"name":"support-agent","scopes":["payments:read","refunds:request","ledger:read"]}' | jq -r .data.key

# 3a. stdio (Claude Desktop / Claude Code / Cursor): install and point the client at it
pip install ./mcp-server
```

Claude Desktop (`claude_desktop_config.json`) or any client that takes the same shape:

```json
{
  "mcpServers": {
    "nexpay": {
      "command": "nexpay-mcp",
      "env": { "NEXPAY_API_URL": "http://localhost:8080", "NEXPAY_AGENT_KEY": "npk_..." }
    }
  }
}
```

Claude Code: `claude mcp add nexpay -e NEXPAY_API_URL=http://localhost:8080 -e NEXPAY_AGENT_KEY=npk_... -- nexpay-mcp`

```bash
# 3b. or Streamable HTTP via compose (published on 127.0.0.1:8765/mcp only)
NEXPAY_AGENT_KEY=npk_... docker compose --profile mcp up -d mcp
```

The HTTP endpoint has no authentication of its own: anyone who can reach it acts with its
key. That's why compose binds it to localhost. Exposing it beyond that needs auth in front
(the SDK supports OAuth), which is a deliberate follow-up, not a default.

### The human side

| Route (merchant JWT) | |
|---|---|
| `POST /v1/agent-keys` · `GET /v1/agent-keys` · `POST /v1/agent-keys/{id}/revoke` | manage keys (VIEWER: read only) |
| `GET /v1/agent-approvals?status=PENDING` | refund requests waiting |
| `POST /v1/agent-approvals/{id}/approve` · `.../reject` | body `{"note": "..."}` optional; 409 if already decided |
| `GET /v1/agent-audit?agentKeyId=&tool=&outcome=` | the audit log |
| `GET /v1/routing/policies?status=PROPOSED` · `POST /v1/routing/policies/{id}/approve` · `.../reject` | routing proposals from agents (ADMIN) |

Routing tools (`get_routing_policy`, `get_routing_stats`, `propose_routing_policy`) need the
`routing:read` / `routing:propose` scopes, which only an ADMIN can grant, because routing is
platform-wide. A proposal never changes routing on its own.

## Tests

| Where | What | Needs |
|---|---|---|
| `mcp-server/tests/test_server.py` (23) | tools listed per scope (incl. routing); exact requests sent; no invented idempotency keys; bad args refused before the API; `../` can't escape the path; errors become MCP tool errors | nothing |
| `mcp-server/tests/test_e2e.py` (1) | a real MCP client spawns `nexpay-mcp` over stdio: pay, retry (replayed), status, ledger, refund request, over-refund refused | running stack + a key |
| `api-py/tests/contract/test_agent_contract.py` (40) | scopes, revocation, cross-merchant isolation, concurrent retries = 1 charge, concurrent approvals = 1 refund, approval re-checks the amount, audit rows + redaction + append-only, per-key rate limit | running stack |
| `api-py/tests/unit/test_agent_access.py` (13) | key format/parsing/hashing, metadata redaction | nothing |

```bash
cd mcp-server && pip install -e ".[dev]" && pytest -q
NEXPAY_E2E_API_URL=http://localhost:8080 NEXPAY_E2E_AGENT_KEY=npk_... pytest -q tests/test_e2e.py
```

## Bugs the tests caught while building this

- **Connection-pool deadlock under concurrent retries.** The audit row is written in its own
  session (it must survive the tool's rollback). The first version did that while still holding
  the request's connection, so 10 parallel calls filled the 10-connection pool and each waited
  forever for a second connection. Fix: release the request's connection before taking one for
  the audit write. Found by `test_concurrent_retries_charge_exactly_once` timing out.
- **Stale identity map when create + charge share a session.** The merchant API creates and
  processes intents in separate requests; `create_payment` does both in one. SQLAlchemy handed
  back the just-built `Transaction` with `gateway` still a plain `str` (not the enum), and
  processing crashed after the intent was committed. The retry path then recovered it, charging
  once, which is the guarantee doing its job, but the root cause was fixed: `populate_existing`
  reloads the pending transaction from the row.

## Known limits

- The audit write happens after the tool runs. If the database fails at exactly that moment,
  the money has moved and the row is missing; this is logged as `agent_audit_write_failed`.
  Writing the audit row in the same transaction as each tool's write would close it.
- `request_refund` checks the refundable amount without a lock (fast feedback); the binding
  check is the locked one at approval time.
- No dashboard UI yet for approvals and keys; the routes are ready for one.
