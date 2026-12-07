"""
Reference consumer for nexpay.transactions.v1: a stand-in for FraudRadar.

It shows the consumer side of the contract in docs/events.md, not a fraud model:
  * dedupe on eventId (delivery is at least once)
  * keep per-merchant state (messages are keyed by merchant id)
  * commit offsets only after the event is handled
  * post anomalies to /v1/agent/fraud/flags with a fraud:flag agent key

The "model" is two transparent rules so the loop can be demoed and tested without ML:
amount far above the merchant's running median, or a payment that needed a 3rd gateway.
FraudRadar replaces score() with its Isolation Forest.

    KAFKA_BOOTSTRAP_SERVERS=localhost:19092 NEXPAY_API_URL=http://localhost:8080 \
    NEXPAY_AGENT_KEY=npk_... python consumer.py
"""
import json
import os
import signal
import statistics
from collections import OrderedDict, defaultdict, deque

import httpx
from confluent_kafka import Consumer

TOPIC = os.getenv("TRANSACTIONS_TOPIC", "nexpay.transactions.v1")
SOURCE = os.getenv("FLAG_SOURCE", "reference-consumer.v1")
AMOUNT_RATIO = float(os.getenv("AMOUNT_RATIO", "5"))
MIN_HISTORY = int(os.getenv("MIN_HISTORY", "5"))


class Seen:
    """Bounded memory of handled event ids (a real service would use Redis or its DB)."""

    def __init__(self, size=100_000):
        self._ids, self._size = OrderedDict(), size

    def add(self, event_id) -> bool:
        if event_id in self._ids:
            return False
        self._ids[event_id] = None
        if len(self._ids) > self._size:
            self._ids.popitem(last=False)
        return True


def score(event, history) -> tuple[float, list[str]]:
    d = event["data"]
    reasons, score = [], 0.0
    if len(history) >= MIN_HISTORY:
        median = statistics.median(history)
        if median > 0 and d["amount"] >= AMOUNT_RATIO * median:
            ratio = d["amount"] / median
            reasons.append(f"amount {ratio:.1f}x this merchant's median")
            score = max(score, min(0.99, 0.6 + ratio / 50))
    if d.get("attempt", 1) >= 3:
        reasons.append(f"needed gateway attempt {d['attempt']}")
        score = max(score, 0.7)
    return score, reasons


def run(stop=lambda: False, max_events=None) -> int:
    consumer = Consumer({
        "bootstrap.servers": os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:19092"),
        "group.id": os.getenv("CONSUMER_GROUP", "reference-fraud-consumer"),
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
    })
    api = httpx.Client(base_url=os.getenv("NEXPAY_API_URL", "http://localhost:8080"), timeout=10,
                       headers={"Authorization": f"Bearer {os.environ['NEXPAY_AGENT_KEY']}"})
    history = defaultdict(lambda: deque(maxlen=200))
    seen, handled, flagged = Seen(), 0, 0
    consumer.subscribe([TOPIC])
    try:
        while not stop() and (max_events is None or handled < max_events):
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                print("kafka error:", msg.error())
                continue
            event = json.loads(msg.value())
            if event.get("type") == "transaction.settled" and seen.add(event["eventId"]):
                d = event["data"]
                s, reasons = score(event, history[d["merchantId"]])
                if reasons:
                    r = api.post("/v1/agent/fraud/flags", json={
                        "transactionId": d["transactionId"], "eventId": event["eventId"],
                        "source": SOURCE, "score": round(s, 3), "reasons": reasons})
                    r.raise_for_status()     # don't commit the offset if the flag didn't land
                    flagged += 1
                    print(f"flagged {d['transactionId']} score={s:.2f} {reasons}")
                if d["status"] == "SUCCESS":
                    history[d["merchantId"]].append(d["amount"])
            handled += 1
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()
        api.close()
    return flagged


if __name__ == "__main__":
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    try:
        run(stop=lambda: bool(stopping))
    except KeyboardInterrupt:
        pass
