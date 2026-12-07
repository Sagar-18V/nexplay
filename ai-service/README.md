# NexPay AI service

A separate FastAPI service for NexPay's AI features. It runs as its own process so that model
latency, model dependencies and model outages never touch the payment path. The Payments API
works exactly the same with this service down.

```
React dashboard ──► Payments API ◄── agent key (routing:read, routing:propose) ── AI service
                         │                                                       ├─ routing-policy agent (LangGraph)
                         └── human approves proposals                            ├─ payments copilot (next phase)
                                                                                 └─ LLM: Ollama | OpenAI-compatible | Claude | fake
```

## Routing-policy agent

It reads per-gateway success rate and latency, asks the model for better weights, checks the
answer with deterministic guardrails, and **files a proposal**. Routing changes only when an
ADMIN approves the proposal in NexPay (`POST /v1/routing/policies/{id}/approve`).

```
load ──► (too little traffic?) ──► stop: insufficient_data   (model not called)
  ▼
propose (LLM, JSON schema) ──► check (guardrails) ──► submit ──► proposed
  ▲                              │  no_change ──► stop
  └── violations fed back ◄──────┘  3 failed tries ──► stop: blocked (nothing submitted)
```

| Guardrail | Why |
|---|---|
| shape: every method, every gateway once, integers, sum 100 | same rules the API enforces, caught before a round trip |
| at most ±`ROUTING_MAX_STEP` (10) points per cell per run | small, reversible steps |
| a method with < `ROUTING_MIN_SAMPLES` (30) attempts can't change | no decisions on noise |
| a gateway with ≥ 90% success (10+ attempts) can't go to 0 | never drop a working gateway |
| rationale 20-2000 chars | the approver needs the evidence |

The Idempotency-Key for a proposal is a hash of (base version, weights), so re-running the
agent on unchanged data returns the same proposal instead of filing duplicates.

## LLM providers

One interface (`complete_json(system, user, schema)`). Every provider constrains output to
a JSON schema, so the agent gets data, never prose to parse.

| `LLM_PROVIDER` | Use | Config |
|---|---|---|
| `ollama` (default) | local, free, private | `OLLAMA_URL`, `LLM_MODEL` (default `llama3.1:8b`) |
| `openai` | OpenAI or any OpenAI-compatible server: Groq, Together, vLLM, LM Studio | `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `LLM_MODEL` |
| `anthropic` | Claude, with adaptive thinking and server-side refusal fallbacks | `ANTHROPIC_API_KEY`, `LLM_MODEL` (default `claude-opus-5-5`) |
| `fake` | CI and tests: a heuristic answers from the same data, so no model and no key | - |

## Caching

One cache with namespaces, in Redis when `REDIS_URL` is set (shared by replicas, survives restarts),
otherwise in-process. A cache failure is logged and treated as a miss; it never fails a request.

| Namespace | Key | TTL |
|---|---|---|
| `llm` | hash of provider, model, schema and prompts | `LLM_CACHE_TTL_S` (1 h) |
| `policy` | the active routing policy | `POLICY_CACHE_TTL_S` (10 s) |
| `stats` | gateway stats per window | `STATS_CACHE_TTL_S` (30 s) |
| `auth` | hash of a dashboard token → its merchant | `AUTH_CACHE_TTL_S` (60 s) |

Hit, miss and error counters per namespace are reported on `GET /health`.

## API

| Route | |
|---|---|
| `GET /health` | provider, model, cache backend and counters |
| `POST /v1/agents/routing/runs` `{"windowMinutes": 60, "dryRun": false}` | run the agent now (ADMIN JWT) |
| `GET /v1/agents/routing/runs` | last 20 runs: outcome, each model attempt, violations, cache hits, timings |

`ROUTING_AGENT_INTERVAL_S=900` also runs it every 15 minutes. Proposals still wait for a human.

## Run

```bash
# 1. as ADMIN, mint the service's agent key (plaintext shown once)
TOKEN=$(curl -s localhost:8080/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@...","password":"..."}' | jq -r .data.accessToken)
curl -s localhost:8080/v1/agent-keys -H "authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"name":"ai-service","scopes":["routing:read","routing:propose"]}' | jq -r .data.key
# 2. put it in ai-service/.env (see .env.example), then start Ollama + the service
cp ai-service/.env.example ai-service/.env
docker compose --profile ai up -d          # pulls llama3.1:8b once (~5 GB)
curl -s localhost:8100/v1/agents/routing/runs -H "authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"dryRun": true}' | jq
```

## Tests

`pytest` (no network): adapters' exact requests and failure handling, cache behaviour, guardrails,
the graph's every outcome (including retry with feedback and blocked), and the HTTP surface. In CI,
`tests/test_e2e.py` also runs the service against the live stack with the fake model and real Redis.
The Ollama and OpenAI adapters are tested against their documented request and response shapes,
not a live model.
