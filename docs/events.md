# Transaction events (for FraudRadar and other consumers)

NexPay publishes one event per settled payment attempt to Kafka, and accepts anomaly
flags back over HTTP. The stream is opt-in (`OUTBOX_ENABLED=1`).

```
POST /process ──► settle_transaction ──┬─ UPDATE transactions        ┐ one Postgres
                                       └─ INSERT outbox_events       ┘ transaction
                                                   │
                     Celery beat "outbox.relay" (every 2 s, one at a time)
                                                   ▼
                          Kafka topic nexpay.transactions.v1 (key = merchantId)
                                                   ▼
                     FraudRadar: consume ─► Isolation Forest ─► anomalies
                                                   │
             POST /v1/agent/fraud/flags (agent key, scope fraud:flag)
                                                   ▼
                    fraud_flags (OPEN) ─► /fraud page ─► a human confirms or dismisses
```

## Why an outbox

Writing to Postgres and then to Kafka is a dual write: a crash between the two loses the
event, and publishing first can announce a payment that then rolls back. The event row is
written in the same database transaction as the settle, so it exists if and only if the
outcome committed. A relay publishes committed rows afterwards. Kafka being down never
fails or slows a payment; events wait in the table and go out when it is back.

## Topic

| | |
|---|---|
| Name | `nexpay.transactions.v1` (`TRANSACTIONS_TOPIC`) |
| Key | merchant id: one merchant's events land on one partition, in order |
| Value | JSON, UTF-8, the envelope below |
| Headers | `event-id`, `event-type`, `schema-version`, `content-type: application/json` |
| Partitions / retention (compose) | 6 / 7 days |

## Event: `transaction.settled` (version 1)

Emitted when a gateway attempt reaches its final state (SUCCESS or FAILED): on the live
path, on fallback attempts, and when the stuck-payment sweeper settles one after a crash.
One payment intent can produce up to three events (one per gateway attempt).

```json
{
  "eventId": "5965af00-4e9a-41b8-b64b-14047c29f1dd",
  "type": "transaction.settled",
  "version": 1,
  "occurredAt": "2026-12-07T16:15:11.377Z",
  "data": {
    "transactionId": "8a7121c3-…",
    "intentId": "16e3b4d5-…",
    "merchantId": "85ad7a7d-…",
    "status": "SUCCESS",
    "amount": 50000,
    "currency": "INR",
    "method": "UPI",
    "gateway": "RAZORX",
    "attempt": 1,
    "latencyMs": 717,
    "feeAmount": 1000,
    "failureReason": null,
    "intentCreatedAt": "2026-12-07T16:15:10.624Z",
    "transactionCreatedAt": "2026-12-07T16:15:10.626Z"
  }
}
```

- `amount` and `feeAmount` are in minor units (paise).
- `attempt` is 1, 2 or 3: later attempts are fallbacks after a decline, a useful signal.
- No customer data: merchant `metadata` (often emails and phone numbers) is never included.

**Compatibility:** fields may be added within version 1; consumers must ignore unknown
fields. Removing or changing a field makes a `version: 2` event (and, if consumers can't
handle both, a `.v2` topic).

## Delivery guarantees

- **At least once.** A row is marked published only after the broker acknowledges it
  (`acks=all`, idempotent producer). A crash after the ack and before the commit sends it
  again, so **dedupe on `eventId`**.
- **Ordering:** in commit order per merchant, from a single relay (Postgres advisory lock).
  If a send fails, later events can overtake it; it is retried on the next run. Don't rely
  on strict order across a broker outage; use `occurredAt` when order matters.
- **Lag:** `GET /v1/metrics/outbox` returns `unpublished` and `oldestAgeSeconds`. Alert on
  the age (the relay or Kafka is down), not the count (that also grows with load).
- **Retention in Postgres:** published rows are deleted after `OUTBOX_RETENTION_HOURS` (72).

## Sending flags back

FraudRadar authenticates with an agent key that has the `fraud:flag` scope. Only an ADMIN
can mint one (a detector sees every merchant's transactions):

```bash
curl -X POST localhost:8080/v1/agent-keys -H "authorization: Bearer $ADMIN_JWT" \
  -H 'content-type: application/json' -d '{"name":"fraudradar","scopes":["fraud:flag"]}'
```

```http
POST /v1/agent/fraud/flags
Authorization: Bearer npk_…

{"transactionId": "8a7121c3-…", "eventId": "5965af00-…", "source": "fraudradar.iforest-v3",
 "score": 0.94, "reasons": ["amount 8.2x merchant median", "3rd gateway attempt"]}
```

| Field | Rule |
|---|---|
| `transactionId` | required; 404 if unknown |
| `source` | required; detector and model version, 1-64 of `[A-Za-z0-9._:-]` |
| `score` | required; 0 to 1, higher = more anomalous |
| `reasons` | up to 10 strings, shown to the reviewer |
| `eventId` | optional; the event that was scored |

`201` creates the flag. The same `(transactionId, source)` again returns the existing flag
with `200` and `"replayed": true`, so retries and re-scores never duplicate the queue.
Every call is in the agent audit log.

**Flags are advice.** They never block, hold or refund a payment. The charge path stays
rules-only; an unsupervised model has no labels and drifts, so a human decides
(`POST /v1/fraud/flags/{id}/review` with `CONFIRMED` or `DISMISSED`, ADMIN only) and any
refund is a separate, deliberate action. Merchants see flags on their own transactions.

## Try it locally

```bash
OUTBOX_ENABLED=1 docker compose --profile events up -d --build
# a reference consumer that stands in for FraudRadar (simple statistics, not ML):
pip install confluent-kafka httpx
NEXPAY_AGENT_KEY=npk_… python examples/fraud-consumer/consumer.py
```
