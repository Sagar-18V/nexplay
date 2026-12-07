# NexPay: Express → FastAPI migration (strangler fig) — complete

NexPay was migrated from Node/Express + Prisma + BullMQ to Python/FastAPI + SQLAlchemy +
Alembic + Celery **without a "migration day"**: an nginx gateway sat in front of both
services and routes moved one at a time, each gated by contract tests recorded from
Express, with a one-line rollback. Step 7 removed Express. Each step is its own branch
(`migration/step-1-…` through `migration/step-7-…`), so the history reads like the rollout.

```
Before:  React ──▶ Express ──▶ Prisma ──▶ Postgres          BullMQ workers (in the API process)
During:  React ──▶ nginx ──┬──▶ Express ──┐                  (shared DB + Redis, route by route)
                           └──▶ FastAPI ──┴──▶ Postgres / Redis
After:   React ──▶ nginx ──▶ FastAPI ──▶ SQLAlchemy ──▶ Postgres (schema: Alembic)
                              └──▶ Celery workers + beat ──▶ Redis
```

## Ground rules (held for every step)
1. **One owner per route** at any moment; ownership lives in `gateway/nginx.conf`.
2. **The contract doesn't change** (paths, status codes, JSON, cookies, error envelope), except deliberate, documented fixes, each with a test proving the old defect (`fixed_in_fastapi`).
3. **Prisma owned the schema until Express was gone**; Alembic took over in Step 7 with a baseline proven identical.
4. **Shared secrets and shared state** (JWT, refresh tokens, rate-limit buckets, DB rows), so either backend could serve any request mid-migration.
5. **Every cutover had a rollback**, and the rollback path was tested.

## Route ownership

| Route | Owner | Step | Notes |
|---|---|---|---|
| `GET /`, `GET /v1/health` | **FastAPI** ✅ | 1, 7 | health is new; `/` moved with Step 7 |
| `GET /v1/metrics` | **FastAPI** ✅ | 4 | reads BullMQ counts from Redis read-only (D11); requires a token since D3 was fixed |
| `GET /v1/auth/me`, `GET /v1/auth/merchants` | **FastAPI** ✅ | 3 | `authenticate` / `require_role` dependencies |
| `POST /v1/auth/register·login·refresh·logout` | **FastAPI** ✅ | 3 | tokens, refresh keys and hashes interchangeable with Express |
| `GET /v1/payments/intents`, `GET /v1/payments/intents/:id` | **FastAPI** ✅ | 4 | offset pagination; bad params → 400 (D1); shares rate-limit keys with Express |
| `POST /v1/payments/intents` | **FastAPI** ✅ | 5 | canary ramped to 100% in Step 6; idempotency (D12, D14) |
| `POST /v1/payments/intents/:id/process` | **FastAPI** ✅ | 5 | atomic claim (D13), fallback, ledger, webhooks via Celery |
| `GET /v1/refunds`, `GET /v1/refunds/:refundId` | **FastAPI** ✅ | 4 | |
| `POST /v1/refunds/transactions/:txnId` | **FastAPI** ✅ | 6 | row-locked over-refund check; Celery `refunds.process`; D20 |
| `GET /v1/reconciliation/runs`, `GET …/runs/:id` | **FastAPI** ✅ | 4 | platform-wide (any merchant can read) |
| `POST /v1/reconciliation/runs/trigger` | **FastAPI** ✅ | 6 | Celery `recon.gateway` ×4, DB-coordinated finalize; D19 |
| `GET /v1/webhooks/failed` | **FastAPI** ✅ | 4 | |
| `POST /v1/webhooks/:id/redeliver` | **FastAPI** ✅ | 6 | fresh Celery task = fresh retry budget |
| Workers: webhooks, refunds, reconciliation | **Celery** ✅ | 5–6 | queues `webhooks`, `refunds`, `recon`; Node BullMQ workers off (`RUN_BULLMQ_WORKERS=0`) |
| Daily reconciliation (02:00 UTC) | **Celery beat** ✅ | 6 | the BullMQ schedule was never registered (D18) |

## Steps
- [x] **1. Facade + skeleton.** nginx gateway, FastAPI service on the shared DB/Redis, request-id propagation, Express-compatible errors and logs, `/v1/health`.
- [x] **2. Foundations + contract tests.** SQLAlchemy models for all 12 Prisma tables, a Prisma-compatible JSON serializer, a schema drift test, a deterministic seed, 44 contract tests (49 goldens) recorded against Express, and a shadow-diff tool (removed in Step 7 with Express).
- [x] **3. Auth.** All six `/v1/auth/*` routes on FastAPI with identical contracts (18 goldens), plus 8 mixed-fleet interop tests: access tokens, refresh tokens, password hashes and logout work across Express ⇄ FastAPI in both directions, so rollback never logs anyone out.
- [ ] **Next: auth hardening** (deliberate behaviour changes, after the parity cutover): refresh-token family revocation on reuse (D2), login/register rate limit keyed on the real client IP (D4, D9).
- [x] **4. Read endpoints.** 8 GET routes on FastAPI. Gate before the flip: contracts green against FastAPI directly and shadow_diff 14/14 (Express vs FastAPI on the same data). nginx routes by **method** on mixed paths, so writes stay on Express. Rate-limit buckets are shared, so splitting traffic doesn't double anyone's limit. BullMQ counts verified against real jobs in delayed/paused/prioritized/active/failed states. D1 fixed (with xfail-strict proof that Express still has it).
- [x] **5. Payment writes (canary 10% → 100% in Step 6).** Create and process intents on FastAPI: gateways, weighted routing, 3-hop fallback, double-entry ledger, gateway stats, webhook events. **Celery replaces BullMQ** for webhook delivery: same HMAC body and signature (your `reciver.js` validates both), 3 attempts with 2 s/4 s backoff, then `FAILED`. nginx sends a sticky share of sessions (hash of the bearer token) to FastAPI; `X-NexPay-Backend: py|node` pins a request. Before ramping: three money bugs reproduced on Express (D12–D14). D13/D14 are hotfixed in Express too, because Express still serves ~90% of writes. Mixed-fleet races (concurrent `/process` split across both backends) charge exactly once.
  - **Ramp:** edit `split_clients` in `gateway/nginx.conf` 10% → 50% → 100%, `nginx -s reload`, watching for 5xx and ledger imbalance. **Rollback:** 0%.
- [x] **6. Queues → Celery.** Refund creation, webhook redelivery and the recon trigger moved to FastAPI and enqueue Celery tasks; the payment canary was ramped to 100%, so nothing produces BullMQ jobs any more. Reconciliation's BullMQ flow (parent waits for 4 children, even failed ones) became 4 Celery tasks plus a **single conditional UPDATE** that finalizes the run when the last one reaches a terminal state: no chord, no result backend, and a dead gateway can't block the run. The settlement generator and engine are bit-identical to Node (tested against output from the real Node code). Celery beat runs the 02:00 UTC reconciliation that BullMQ never actually scheduled (D18).
  - **Drain-and-switch (how it was cut over):** 1) route every producer to FastAPI (nginx) → 2) `python -m app.ops.bullmq_drain --wait 600` until `DRAINED` (Node workers finish in-flight jobs) → 3) `RUN_BULLMQ_WORKERS=0` on Express and restart. **Rollback:** route back in nginx *and* set `RUN_BULLMQ_WORKERS=1`, or Express's jobs sit in Redis unprocessed.
- [x] **7. Decommission Express.** Alembic owns the schema: revision `0001_prisma_baseline` is Prisma's four migrations verbatim, and a `pg_dump --schema-only` diff of a Prisma-built vs an Alembic-built database is **empty (60 DDL statements)**. `python -m app.ops.migrate` (the compose `migrate` service) handles every database state: fresh → build; Prisma-managed → verify all 4 Prisma migrations applied, stamp baseline, upgrade; unmanaged → refuse unless `--adopt-unmanaged`. Revision `0002` makes idempotency keys **unique per merchant** (the real fix for D14/D20), built with `CREATE UNIQUE INDEX CONCURRENTLY` before the old index is dropped: applied to the live local database with 60/60 health checks passing during it. Models now match the database exactly (Prisma naming convention, `ON DELETE RESTRICT ON UPDATE CASCADE`, unique indexes), so `alembic revision --autogenerate` is a verified no-op and can't emit a destructive migration. `/v1/metrics` queue counts come from Celery's broker + job outcomes in the DB (same response shape). `backend/` deleted; nginx is a plain reverse proxy; the merchant webhook verifier lives on in `examples/webhook-receiver/`. **Verified from scratch:** empty database → `migrate` → full suite green, no Node or Prisma anywhere.

## Tests
| Suite | What it proves | Needs |
|---|---|---|
| `tests/unit` (121) | JS-compatible semantics (Number, toFixed, Math.round, mulberry32), fees, routing, ledger balance, HMAC bytes vs Node, Celery retry/dead-letter/finalize policies, metrics parsing, agent key format + audit redaction | nothing |
| `tests/integration` (35) | models == migrated DB: tables, columns, types, FKs, enum labels, per-merchant unique indexes, at Alembic head, **autogenerate is a no-op** | `TEST_DATABASE_URL` |
| `tests/contract` (101) | black-box HTTP behaviour == Express goldens; money invariants (one charge per intent, balanced ledger, no over-refund) under concurrency; async flows through Celery; agent API (40: scopes, idempotent retries, refund approvals, audit) | running stack + **disposable** DB |

```bash
cd api-py && pip install -r requirements-dev.txt
pytest -q tests/unit

docker compose up -d --build                         # migrate runs first, then api/worker/beat/gateway
export TEST_DATABASE_URL=postgresql://nexpay:nexpay_dev@localhost:5432/nexpay
pytest -q tests/integration

export CONTRACT_BASE_URL=http://localhost:8080 CONTRACT_DATABASE_URL=$TEST_DATABASE_URL \
       CONTRACT_REDIS_URL=redis://localhost:6379 CONTRACT_ALLOW_RESET=1   # TRUNCATES all tables
pytest -q tests/contract

DATABASE_URL=$TEST_DATABASE_URL alembic check        # models vs migrations
```
The seed refuses to run without `CONTRACT_ALLOW_RESET=1` and refuses hosted hosts (Neon/Upstash/AWS).
Goldens were recorded from Express (Steps 2–6). To replay them against Express itself, check out
`migration/step-6-celery`, where the interop tests, shadow diff and `CONTRACT_TARGET=express` live.

### New schema changes from now on
Edit `app/db/models.py` → `alembic revision --autogenerate -m "..."` → review → `python -m app.ops.migrate`.
For big tables, build indexes `CONCURRENTLY` inside `op.get_context().autocommit_block()` (see `0002`).

## Porting traps (caught by tests, not Express bugs)
- JS `toFixed` rounds exact binary ties **up**, Python's `format()` rounds them to **even**: 1 success / 15 failures is `"6.3%"` in Node and would have been `"6.2%"` in Python. `metrics.js_to_fixed` uses `Decimal` + `ROUND_HALF_UP`.
- JS `Number()` ≠ Python `float()`: `float('nan')`, `float('inf')` and `float('1_000')` parse in Python but are `NaN` in JS, while `' 0x10 '` is 16 in JS and an error in Python. See `http.js_number`.
- **Unordered Prisma `include`s return rows in database order, not primary-key order.** Step 4 sorted recon `gatewayJobs` by id; seeded runs had ascending ids, so goldens passed, until Step 6 created runs with random UUIDs and **shadow_diff flagged the mismatch**. Fixed by running the same unordered query, plus a stable `createdAt` sort with no id tie-break for discrepancies (a batch shares one `createdAt`, like `createMany`).
- mulberry32 needs JS 32-bit semantics in Python: `Math.imul`, `>>>`, `| 0` (see `services/reconciliation.py`); checked against the real Node generator's output.
- JS `Math.round` rounds halves **up**, Python's `round()` to **even**: `round(2.5) == 2`. Fee formulas use `math.floor(x + 0.5)` (`gateways._js_round`).
- Express sets `X-RateLimit-*` *before* the handler, so they appear even on error responses. Dependencies stash headers on `request.state.response_headers`, and the middleware applies them to every response.

## Findings & decisions log
Behaviour discovered while writing the contracts. Each has a decision so nothing changes by accident.

| # | Finding (Express today) | Decision |
|---|---|---|
| D1 | `GET /payments/intents?limit=abc` → `Number('abc')=NaN` → **500, leaking the raw Prisma error** (file path, code excerpt, merchantId) to the client. Same for `offset=-1`, fractional values and unknown `?status=`, on intents and refunds. | **Fixed in Step 4**: 400 with the normal envelope. Goldens hand-written for the fixed contract; marked `fixed_in_fastapi`, so with `CONTRACT_TARGET=express` they must fail (strict xfail). Valid odd input (`limit=0`, `' 0x2 '`, `''`) still behaves like JS `Number()`. |
| D2 | Refresh tokens **rotate** and a used token is rejected, but there is no reuse/theft detection (no token family, no revoke-all on replay). | Preserve in Step 3; add family revocation afterwards as a separate, visible change. |
| D3 | `GET /v1/metrics` has **no auth** and exposes queue counts and gateway success rates. | **Fixed** (post-cutover): `authenticate` dependency, 401 without a valid token. Any role may read it, because every merchant's dashboard and routing pages are built from it and it holds platform aggregates only, no tenant rows. ADMIN-only would need those pages reworked first. |
| D4 | The `auth` rate-limit tier (10/min) is defined but **never applied**: login/register are not rate-limited. | Moved to Step 3b: a parity cutover must not change behaviour. |
| D5 | `authenticate`/`requireRole` 401/403 bodies have **no `requestId`** (hand-written responses), while errors from `next(err)` do. | Preserve exactly; goldens pin both shapes. |
| D6 | Malformed JSON → 400 with V8's `JSON.parse` message text. | **Accepted deviation**: status + envelope are contract, message text isn't. |
| D7 | Non-string `email`/`password`/`name` (e.g. `{"email": 1}`) reach Prisma/bcrypt → **500 with internals**. A request with no JSON body also 500s (`Cannot destructure property of req.body`). | **Fixed in FastAPI**: 400 with the same "required" message. No golden depended on the 500. |
| D8 | `refresh` does `GET` then `DEL` in two round trips: a check-then-act race where concurrent refreshes with one token could both succeed. **Not reproducible locally** (40 concurrent requests → 1 success, 5/5 rounds); the window grows with remote Redis latency (Upstash) and multiple instances. | **Fixed in FastAPI** with atomic `GETDEL`: same contract, race impossible by construction. |
| D9 | Express's limiter keys anonymous traffic on `req.ip`, which behind nginx is **the gateway's IP**, so all anonymous clients share one bucket. | Step 3b keys on `X-Real-IP` set by our gateway (trusted hop only). |
| D10 | Worker `'failed'` handlers (recon-gateway, refunds, webhooks) were `async` with no try/catch. A throwing DB update became an unhandled rejection and **Node exited**, and since workers run in the API process, one poison job took the whole HTTP API down. Reproduced during Step 4 testing. | **Hotfixed in Express** (`safeHandler`, separate commit): log and continue. Root fix in Step 6: workers in their own process. |
| D11 | BullMQ's `getJobCounts()` script **writes** while counting (RPOPs a deprecated `0:` marker off the wait list). | FastAPI applies the same correction to the number but never writes: a migrated read must not mutate queues another service owns. |
| D12 | Concurrent creates with one `Idempotency-Key` → unique-index failure → **500 echoing Prisma's error with the source file, line numbers and code excerpt**. Reproduced: 10 parallel → 5×500. | **Fixed in FastAPI**: catch the conflict and return the idempotent replay (1×201, 9×200, one intent). Not hotfixed in Express (no money impact); `fixed_in_fastapi`. |
| D13 | `/process` read the status, checked `=== 'CREATED'` in JS, then wrote `PROCESSING`. **Concurrent calls each charged the customer and wrote ledger entries.** Reproduced: 30 simultaneous calls, 5 of 8 rounds charged more than once, up to 4× (₹2,000 debited on a ₹500 intent). | **Fixed in FastAPI** (one conditional `UPDATE … WHERE status='CREATED' RETURNING`) **and hotfixed in Express** (`updateMany` + count), since Express serves writes during the canary. After: 0 of 8. Mixed-fleet race test: exactly one charge. |
| D14 | Idempotency keys are globally unique and the replay lookup ignored the merchant: **merchant B reusing A's key got A's intent (amount, customer email) with a 200.** Reproduced. | **Fixed in both**: 409, revealing nothing. **Step 7:** keys are now unique per merchant (Alembic `0002`), so another merchant's identical key is simply a new request. |
| D15 | StripeIN's fee is 2.9% + ₹3 flat, so for payments under about ₹3.09 the fee exceeds the amount and the ledger credits the merchant a **negative** `MERCHANT_PAYABLE` (₹1.25 → −₹1.79). Balanced, but wrong. | **Preserved** (pinned by a unit test). Business decision needed: minimum amount or fee cap. |
| D16 | Webhook URLs are merchant-supplied and the worker POSTs to them as-is: **SSRF** (a merchant can point it at internal hosts). Same in Celery port. | **Fixed** (post-cutover, `app/core/outbound.py`). Registration: http(s) only, no credentials, no private/loopback/link-local IP literals, `localhost`, single-label or `.internal` names (400). Delivery: resolve, refuse if any address is non-public, then connect to that exact IP (Host header + TLS SNI keep the original name), so DNS rebinding can't swap the address between check and connect. No redirects, no env proxy. Blocked deliveries dead-letter at once without retries. `WEBHOOK_ALLOW_PRIVATE_NETWORKS=1` is a local-dev escape hatch. |
| D17 | If the process dies mid-`/process` (after the claim, before the outcome commits), the intent stays `PROCESSING` forever. Same in both. | **Fixed** (post-migration). Each charge sends its transaction id to the gateway as an idempotency reference; the gateway records the outcome under it (simulated in Redis). A Celery beat sweeper (`payments.recover_stuck`, every 60 s) takes intents idle in `PROCESSING` > 120 s, asks the gateway per pending transaction, captures (with ledger) or fails accordingly, and **voids** references the gateway never saw so a late charge can't land. Keyed by transaction, not intent, because one intent can fall back across 3 gateways. All outcome writes are compare-and-set, so the sweeper and a slow live request can't double-book. Reproduced with `kill -9` mid-`/process` → recovered to `FAILED`/`charge_voided`, no ledger rows. |
| D18 | The 02:00 daily reconciliation was **never scheduled**: `registerReconciliationSchedule()` and `schedulerWorker` exist but nothing imports or calls them. Reconciliation only ever ran when someone hit the manual trigger. | **Fixed**: Celery beat, `crontab(hour=2, minute=0)` UTC, `recon.daily` (idempotent via unique `runDate`). |
| D19 | The settlement generator reads `p.updatedAt`, which transactions don't have. **Any gateway with payments that day crashed** (`Cannot read properties of undefined (reading 'toISOString')`) → 3 attempts → `FAILED`; the run was labelled `PARTIAL`, hiding it. Reproduced: today's run → RAZORX/STRIPEIN/PAYFLOW FAILED, SWIFTPAY (no payments) COMPLETED. **Reconciliation could never succeed in production.** | **Fixed in FastAPI**: `settled_at` from `createdAt` (unused downstream). Same run → 4/4 COMPLETED on the first attempt. `fixed_in_fastapi`. |
| D20 | Same flaw as D14 on refunds: **merchant B reusing A's refund `Idempotency-Key` got A's refund** (amount, reason). Reproduced. | **Fixed in FastAPI** (409), then properly in Step 7 with per-merchant keys (Alembic `0002`). |
