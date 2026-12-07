# NexPay

[![CI](https://github.com/Sagar-18V/nexplay/actions/workflows/ci.yml/badge.svg)](https://github.com/Sagar-18V/nexplay/actions/workflows/ci.yml)

Payment orchestration: multi-gateway routing with fallback, double-entry ledger, refunds,
HMAC-signed webhooks, daily reconciliation, React dashboard, and an **MCP server** so AI
agents can take payments safely: scoped keys, idempotent writes, human-approved refunds,
append-only audit log. **[mcp-server/README.md](mcp-server/README.md)**.

**Stack:** FastAPI · SQLAlchemy 2 (async) · Alembic · Celery + beat · PostgreSQL · Redis · nginx · React/Vite · MCP (Python SDK)

Migrated from Express + Prisma + BullMQ with a strangler-fig rollout. How it was done,
the 20 findings logged along the way (including double charges, cross-merchant data
leaks and a reconciliation job that could never succeed), each reproduced before it was fixed:
**[MIGRATION.md](MIGRATION.md)**.

```bash
cp api-py/.env.example api-py/.env      # JWT secrets
docker compose up -d --build            # migrate -> api, worker, beat -> gateway on :8080
curl localhost:8080/v1/health
cd frontend && npm install && npm run dev
docker compose --profile ai up -d       # optional: Ollama + AI service (see ai-service/README.md)
OUTBOX_ENABLED=1 docker compose --profile events up -d   # optional: Kafka event stream (docs/events.md)
```

| Path | What |
|---|---|
| `api-py/app/routers` | HTTP API (`/v1/auth`, `/v1/payments`, `/v1/refunds`, `/v1/webhooks`, `/v1/reconciliation`, `/v1/metrics`, `/v1/routing`, `/v1/fraud`, `/v1/agent`, `/v1/agent-keys`, `/v1/agent-approvals`, `/v1/agent-audit`) |
| `api-py/app/services` | payments, refunds, gateways, routing, ledger, reconciliation engine |
| `api-py/app/services/routing.py` | weighted gateway selection; weights are a versioned **routing policy** (propose, human approve, restore) |
| `api-py/app/services/outbox.py`, `outbox_relay.py` | transactional outbox and its Kafka relay: one `transaction.settled` event per settled attempt. **[docs/events.md](docs/events.md)** |
| `api-py/app/services/fraud_flags.py` | anomaly flags posted back by FraudRadar, reviewed by a human |
| `api-py/app/core/agent_access.py` | agent keys, scopes, per-key rate limits, audit log |
| `ai-service` | AI service (FastAPI + LangGraph): routing-policy agent; pluggable LLMs (Ollama default, OpenAI-compatible, Claude); Redis cache. **[ai-service/README.md](ai-service/README.md)** |
| `mcp-server` | `nexpay-mcp`: 7 MCP tools over `/v1/agent` (payments, refunds, ledger, routing) (stdio or Streamable HTTP) |
| `api-py/app/worker` | Celery tasks: webhook delivery, refunds, reconciliation, beat schedule |
| `api-py/migrations` | Alembic (0001 = Prisma baseline, 0002 = per-merchant idempotency keys, 0003 = agent keys, refund approvals, audit log, 0004 = routing policy versions, 0005 = outbox events and fraud flags) |
| `gateway/nginx.conf` | edge proxy |
| `examples/webhook-receiver` | merchant-side signature verification |
| `examples/fraud-consumer` | reference Kafka consumer standing in for FraudRadar (dedupe, per-merchant state, posts flags) |

## Routing policy

Gateway weights used to be constants in code. They are now rows in `routing_policies`:
one `ACTIVE` version at a time (a partial unique index enforces it), and every change is a
proposal with a rationale that an ADMIN approves. Version 1 is the old constants, so
behaviour is unchanged until someone approves a new version.

- **Who can change it:** ADMIN only (`POST /v1/routing/policies`, `/approve`, `/reject`, `/restore`).
  Routing is platform-wide, so merchants can read it but not change it.
- **Agents propose, humans decide:** an agent key with `routing:propose` (only an ADMIN can
  mint one) calls `POST /v1/agent/routing/proposals`. It can't approve: that needs a JWT.
- **No silent overwrite:** a proposal records the version it was written against; if another
  version was approved since, approval returns 409 and asks for a fresh proposal.
- **Rollback appends:** `restore` copies an old version's weights into a new version, so the
  history always reads forward.
- **Hot path:** the active weights are cached in-process for 5 s; approving clears the cache
  in that process, and other processes pick the change up within 5 s.
- **Signals:** `GET /v1/routing/stats?windowMinutes=60` gives success rate and p50/p95 latency
  per gateway and method from recent transactions, next to each cell's current weight.

## Transaction events and fraud flags

Every settled payment attempt becomes a `transaction.settled` event on Kafka
(`nexpay.transactions.v1`), for FraudRadar, a separate anomaly-detection service. Contract,
guarantees and how to run it: **[docs/events.md](docs/events.md)**.

- **No dual write:** the event row is inserted in the same Postgres transaction as the
  settle (transactional outbox), so it exists if and only if the payment outcome committed.
  A Celery beat relay publishes it; Kafka being down never fails a payment.
- **At least once, ordered per merchant:** rows are marked published only after the broker
  acks; one relay runs at a time (advisory lock); messages are keyed by merchant id.
  Consumers dedupe on `eventId`. Lag: `GET /v1/metrics/outbox`.
- **Flags come back as advice:** FraudRadar posts anomalies to `/v1/agent/fraud/flags` with
  an ADMIN-minted `fraud:flag` key (idempotent per transaction and model). They land in a
  review queue (`/v1/fraud/flags`, Fraud Review page). Nothing blocks or refunds a payment
  on a model score: the charge path stays rules-only and a human decides.
