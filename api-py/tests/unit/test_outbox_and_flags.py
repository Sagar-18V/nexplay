"""Phase 4 contracts that need no database: the event body, the Kafka message, flag input."""
import json
from datetime import datetime

import pytest

from app.core.errors import AppError
from app.db.enums import Gateway, PaymentMethod, TransactionStatus
from app.db.models import OutboxEvent, PaymentIntent, Transaction
from app.services.fraud_flags import parse_flag
from app.services.outbox import transaction_settled_payload
from app.services.outbox_relay import InMemoryPublisher, to_message

T0 = datetime(2026, 12, 7, 10, 0, 0, 123000)


def _payload(**txn_overrides):
    intent = PaymentIntent(id="pi_1", merchant_id="m_1", amount=50_000, currency="INR", method=PaymentMethod.UPI,
                           idempotency_key="k", metadata_={"email": "customer@example.com"}, created_at=T0)
    txn = Transaction(id="tx_1", intent_id="pi_1", gateway=Gateway.RAZORX, amount=50_000,
                      status=TransactionStatus.SUCCESS, latency_ms=310, fee_amount=1_000, created_at=T0,
                      **txn_overrides)
    return transaction_settled_payload(event_id="ev_1", occurred_at=T0, txn=txn, intent=intent, attempt=2)


def test_transaction_settled_v1_shape_is_stable():
    # FraudRadar parses exactly this. Changing it is a v2 event, not an edit (docs/events.md).
    assert _payload() == {
        "eventId": "ev_1", "type": "transaction.settled", "version": 1, "occurredAt": "2026-12-07T10:00:00.123Z",
        "data": {"transactionId": "tx_1", "intentId": "pi_1", "merchantId": "m_1", "status": "SUCCESS",
                 "amount": 50_000, "currency": "INR", "method": "UPI", "gateway": "RAZORX", "attempt": 2,
                 "latencyMs": 310, "feeAmount": 1_000, "failureReason": None,
                 "intentCreatedAt": "2026-12-07T10:00:00.123Z", "transactionCreatedAt": "2026-12-07T10:00:00.123Z"},
    }


def test_event_never_carries_merchant_metadata():
    # metadata often holds customer PII; the event stream must not spread it.
    assert "customer@example.com" not in json.dumps(_payload())


def test_message_is_keyed_by_merchant_with_event_headers():
    row = OutboxEvent(id="ev_1", topic="nexpay.transactions.v1", key="m_1", event_type="transaction.settled",
                      payload=_payload())
    msg = to_message(row)
    assert (msg.topic, msg.key) == ("nexpay.transactions.v1", "m_1")
    assert json.loads(msg.value) == _payload()
    assert msg.headers == {"event-id": "ev_1", "event-type": "transaction.settled", "schema-version": "1",
                           "content-type": "application/json"}


def test_in_memory_publisher_reports_per_message():
    pub = InMemoryPublisher(fail=lambda m: "boom" if m.key == "bad" else None)
    row = lambda key: to_message(OutboxEvent(id=key, topic="t", key=key, event_type="x", payload={"version": 1}))  # noqa: E731
    assert pub.publish([row("ok"), row("bad")]) == [None, "boom"]
    assert [m.key for m in pub.sent] == ["ok"]


VALID = {"transactionId": "tx_1", "source": "fraudradar.iforest-v1", "score": 0.93,
         "reasons": ["amount 8x merchant median"], "eventId": "ev_1"}


def test_parse_flag_accepts_a_valid_flag():
    assert parse_flag(VALID) == {"transaction_id": "tx_1", "source": "fraudradar.iforest-v1", "score": 0.93,
                                 "reasons": ["amount 8x merchant median"], "event_id": "ev_1"}
    assert parse_flag({**VALID, "score": 1, "reasons": [], "eventId": None})["score"] == 1.0


@pytest.mark.parametrize("patch", [
    {"transactionId": None}, {"transactionId": ""}, {"source": ""}, {"source": "has space"}, {"source": "x" * 65},
    {"score": -0.1}, {"score": 1.5}, {"score": "0.9"}, {"score": True}, {"score": float("nan")},
    {"reasons": "not a list"}, {"reasons": [""]}, {"reasons": ["x"] * 11}, {"reasons": [1]},
    {"eventId": ""}, {"eventId": 5},
])
def test_parse_flag_rejects_bad_input(patch):
    with pytest.raises(AppError) as exc:
        parse_flag({**VALID, **patch})
    assert exc.value.status == 400
