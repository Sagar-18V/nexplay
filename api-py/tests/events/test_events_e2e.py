"""
The whole Phase 4 loop against a running stack: API (OUTBOX_ENABLED=1) + Celery worker and
beat + Kafka/Redpanda, with the reference consumer standing in for FraudRadar.

    EVENTS_E2E_API_URL=http://localhost:8000 EVENTS_E2E_KAFKA=localhost:9092 \
    pytest tests/events -q

payments -> outbox rows -> relay -> Kafka -> consumer scores -> POST flag -> review queue.
"""
import importlib.util
import os
import time
import uuid
from pathlib import Path

import httpx
import pytest

API = os.getenv("EVENTS_E2E_API_URL")
KAFKA = os.getenv("EVENTS_E2E_KAFKA")
pytestmark = pytest.mark.skipif(not (API and KAFKA), reason="EVENTS_E2E_API_URL / EVENTS_E2E_KAFKA not set")

CONSUMER = Path(__file__).resolve().parents[3] / "examples" / "fraud-consumer" / "consumer.py"


def _load_consumer():
    spec = importlib.util.spec_from_file_location("fraud_consumer", CONSUMER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _login(api, email, password="password123"):
    r = api.post("/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['data']['accessToken']}"}


def _pay(api, auth, amount):
    r = api.post("/v1/payments/intents", json={"amount": amount, "method": "CARD"},
                 headers={**auth, "Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    intent = r.json()["data"]
    r = api.post(f"/v1/payments/intents/{intent['id']}/process", headers=auth)
    assert r.status_code in (200, 402), r.text      # 402 = every gateway declined; still events
    return intent["id"]


def test_settled_payments_reach_the_consumer_and_come_back_as_flags():
    with httpx.Client(base_url=API, timeout=30) as api:
        tag = uuid.uuid4().hex[:8]
        email = f"events-{tag}@nexpay.test"
        r = api.post("/v1/auth/register", json={"name": f"Events {tag}", "email": email, "password": "password123"})
        assert r.status_code == 201, r.text
        merchant = _login(api, email)
        admin = _login(api, "admin@nexpay.test")
        key = api.post("/v1/agent-keys", json={"name": f"fraud-e2e-{tag}", "scopes": ["fraud:flag"]}, headers=admin)
        assert key.status_code == 201, key.text

        for _ in range(8):
            _pay(api, merchant, 10_000)
        big = _pay(api, merchant, 900_000)
        txns = api.get(f"/v1/payments/intents/{big}", headers=merchant).json()["data"]["transactions"]
        big_txns = {t["id"] for t in txns}

        # The relay runs every 2 s; wait until nothing is left to publish.
        deadline = time.monotonic() + 60
        while api.get("/v1/metrics/outbox", headers=admin).json()["data"]["unpublished"] and time.monotonic() < deadline:
            time.sleep(0.5)

        os.environ.update(KAFKA_BOOTSTRAP_SERVERS=KAFKA, NEXPAY_API_URL=API,
                          NEXPAY_AGENT_KEY=key.json()["data"]["key"], CONSUMER_GROUP=f"e2e-{tag}",
                          FLAG_SOURCE=f"e2e.{tag}")
        consumer = _load_consumer()
        stop_at = time.monotonic() + 45

        def done():
            if time.monotonic() > stop_at:
                return True
            flags = api.get("/v1/fraud/flags?status=OPEN&limit=100", headers=merchant).json()["data"]
            return any(f["transactionId"] in big_txns for f in flags)

        consumer.run(stop=done)

        flags = api.get("/v1/fraud/flags?limit=100", headers=merchant).json()["data"]
        ours = [f for f in flags if f["source"] == f"e2e.{tag}"]
        assert ours, "the consumer never flagged the outlier"
        assert {f["transactionId"] for f in ours} <= big_txns       # only the 90x payment, nothing normal
        flag = ours[0]
        assert flag["merchantId"] and flag["eventId"] and "median" in " ".join(flag["reasons"])

        r = api.post(f"/v1/fraud/flags/{flag['id']}/review", json={"decision": "CONFIRMED"}, headers=admin)
        assert r.status_code == 200 and r.json()["data"]["status"] == "CONFIRMED"
