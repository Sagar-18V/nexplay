"""A fake Payments API (httpx.MockTransport) so the AI service is tested with no network."""
import json

import httpx
import pytest

from app.cache import Cache, MemoryBackend
from app.nexpay import NexPayAgent

METHODS = ("CARD", "UPI", "NET_BANKING", "WALLET")
V1 = {
    "CARD": [("RAZORX", 40), ("STRIPEIN", 35), ("PAYFLOW", 15), ("SWIFTPAY", 10)],
    "UPI": [("RAZORX", 60), ("PAYFLOW", 30), ("STRIPEIN", 5), ("SWIFTPAY", 5)],
    "NET_BANKING": [("RAZORX", 45), ("PAYFLOW", 35), ("STRIPEIN", 10), ("SWIFTPAY", 10)],
    "WALLET": [("SWIFTPAY", 40), ("RAZORX", 30), ("PAYFLOW", 20), ("STRIPEIN", 10)],
}


def policy(version=1, weights=V1) -> dict:
    return {"id": f"p{version}", "version": version, "status": "ACTIVE",
            "weights": {m: [{"gateway": g, "weight": w} for g, w in rows] for m, rows in weights.items()}}


def stats(traffic: dict | None = None, window=60) -> dict:
    """traffic: {(method, gateway): (attempts, successRate)}; everything else has no traffic."""
    traffic = traffic or {}
    weights = {m: dict(rows) for m, rows in V1.items()}
    cells = []
    for m in METHODS:
        for g in ("RAZORX", "STRIPEIN", "PAYFLOW", "SWIFTPAY"):
            attempts, rate = traffic.get((m, g), (0, None))
            cells.append({"gateway": g, "method": m, "weight": weights[m][g], "attempts": attempts,
                          "successes": round(attempts * rate) if rate is not None else 0,
                          "failures": 0, "successRate": rate, "p50LatencyMs": 120 if attempts else None,
                          "p95LatencyMs": 300 if attempts else None})
    return {"windowMinutes": window, "policyVersion": 1, "cells": cells}


# CARD: StripeIn is clearly worse than RazorX; plenty of traffic. Other methods: quiet.
BUSY_CARD = {("CARD", "RAZORX"): (60, 0.97), ("CARD", "STRIPEIN"): (50, 0.80),
             ("CARD", "PAYFLOW"): (20, 0.95), ("CARD", "SWIFTPAY"): (12, 0.90)}


FAILED_INTENT = {
    "id": "11111111-2222-4333-8444-555555555555", "status": "FAILED", "amount": 49900, "method": "UPI",
    "transactions": [
        {"gateway": "RAZORX", "status": "FAILED", "failureReason": "bank_timeout"},
        {"gateway": "PAYFLOW", "status": "FAILED", "failureReason": "upi_timeout"},
        {"gateway": "SWIFTPAY", "status": "FAILED", "failureReason": "gateway_overloaded"},
    ],
}


class FakePayments:
    def __init__(self, *, policy_doc=None, stats_doc=None, me=None, down=False):
        self.policy_doc = policy_doc or policy()
        self.stats_doc = stats_doc or stats(BUSY_CARD)
        self.me = me or {"id": "admin", "role": "ADMIN"}
        self.down = down
        self.requests: list[httpx.Request] = []
        self.proposals: dict[str, dict] = {}
        self.intents = {FAILED_INTENT["id"]: FAILED_INTENT}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("down")
        path = request.url.path
        if path == "/v1/auth/me":
            if request.headers.get("authorization") != "Bearer good-token":
                return httpx.Response(401, json={"success": False, "message": "Invalid or expired token"})
            return httpx.Response(200, json={"success": True, "data": self.me})
        if path.startswith(("/v1/payments", "/v1/routing/", "/v1/metrics", "/v1/webhooks")):
            if request.headers.get("authorization") != "Bearer good-token":
                return httpx.Response(401, json={"success": False, "message": "Invalid or expired token"})
            if path == "/v1/payments/intents":
                items = [i for i in self.intents.values()
                         if request.url.params.get("status") in (None, i["status"])]
                return httpx.Response(200, json={"success": True, "data": items,
                                                 "meta": {"total": len(items), "limit": 10, "offset": 0}})
            if path.startswith("/v1/payments/intents/"):
                intent = self.intents.get(path.rsplit("/", 1)[1])
                if intent is None:
                    return httpx.Response(404, json={"success": False, "message": "Payment intent not found"})
                return httpx.Response(200, json={"success": True, "data": intent})
            if path == "/v1/routing/policy":
                return httpx.Response(200, json={"success": True, "data": self.policy_doc})
            if path == "/v1/routing/stats":
                return httpx.Response(200, json={"success": True, "data": self.stats_doc})
            if path == "/v1/webhooks/failed":
                return httpx.Response(200, json={"success": True, "data": []})
            return httpx.Response(200, json={"success": True, "data": {"totals": {}}})
        if path == "/v1/agent/routing/policy":
            return httpx.Response(200, json={"success": True, "data": self.policy_doc})
        if path == "/v1/agent/routing/stats":
            return httpx.Response(200, json={"success": True, "data": self.stats_doc})
        if path == "/v1/agent/routing/proposals":
            key = request.headers["idempotency-key"]
            if key in self.proposals:
                return httpx.Response(200, json={"success": True, "data": {**self.proposals[key], "replayed": True}})
            body = json.loads(request.content)
            self.proposals[key] = {"id": f"prop-{len(self.proposals) + 1}", "status": "PROPOSED", **body}
            return httpx.Response(202, json={"success": True, "data": {**self.proposals[key], "replayed": False}})
        return httpx.Response(404, json={"success": False, "message": "not found"})

    def posted(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]


@pytest.fixture
def cache():
    return Cache(MemoryBackend(), "test:")


@pytest.fixture
def payments():
    return FakePayments()


@pytest.fixture
def nexpay(payments, cache):
    return NexPayAgent("http://nexpay.test", "npk_0123456789ab_secret", cache, policy_ttl_s=10, stats_ttl_s=30,
                       transport=httpx.MockTransport(payments.handler))
