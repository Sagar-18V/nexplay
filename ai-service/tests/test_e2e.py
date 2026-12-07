"""
The AI service against a LIVE NexPay stack (CI's contract job runs this after the contract
suite). Skipped unless AI_E2E_API_URL is set. The model is the fake one (no download, no key);
everything else is real: admin login, ADMIN-minted agent key with routing scopes, real
payments generating stats, the HTTP route, the agent graph, and a PROPOSED policy in NexPay.

    AI_E2E_API_URL=http://localhost:8000 pytest tests/test_e2e.py
"""
import os
import time
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

API = os.getenv("AI_E2E_API_URL")
pytestmark = pytest.mark.skipif(not API, reason="AI_E2E_API_URL not set")
PASSWORD = "password123"


def _post(c: httpx.Client, url: str, **kw) -> httpx.Response:
    """The suites before this one share the stack's rate limits; wait them out instead of failing."""
    for _ in range(4):
        r = c.post(url, **kw)
        if r.status_code != 429:
            return r
        time.sleep(min(int(r.headers.get("retry-after", "20")), 61))
    return r


def _login(c: httpx.Client, email: str) -> str:
    r = _post(c, "/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return r.json()["data"]["accessToken"]


@pytest.fixture(scope="module")
def live():
    with httpx.Client(base_url=API, timeout=30) as c:
        admin = _login(c, "admin@nexpay.test")
        alpha = _login(c, "alpha@nexpay.test")
        r = _post(c, "/v1/agent-keys", json={"name": "ai-service-e2e", "scopes": ["routing:read", "routing:propose"]},
                   headers={"Authorization": f"Bearer {admin}"})
        assert r.status_code == 201, r.text
        key = r.json()["data"]
        # Traffic so the stats window has something to reason about.
        for _ in range(12):
            r = _post(c, "/v1/payments/intents", json={"amount": 50000, "method": "CARD"},
                       headers={"Authorization": f"Bearer {alpha}", "Idempotency-Key": f"ai-e2e-{uuid.uuid4().hex}"})
            assert r.status_code == 201, r.text
            _post(c, f"/v1/payments/intents/{r.json()['data']['id']}/process",
                   headers={"Authorization": f"Bearer {alpha}"})
        yield {"admin": admin, "alpha": alpha, "key": key, "client": c}


@pytest.fixture
def service(live, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("NEXPAY_API_URL", API)
    monkeypatch.setenv("NEXPAY_AGENT_KEY", live["key"]["key"])
    monkeypatch.setenv("ROUTING_MIN_SAMPLES", "5")
    monkeypatch.delenv("REDIS_URL", raising=False)
    from app.config import get_settings
    from app.main import create_app
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        yield client
    get_settings.cache_clear()


def test_merchant_cannot_run_the_agent(service, live):
    r = service.post("/v1/agents/routing/runs", json={}, headers={"Authorization": f"Bearer {live['alpha']}"})
    assert r.status_code == 403


def test_admin_run_reads_live_data_and_can_only_propose(service, live):
    before = live["client"].get("/v1/routing/policy", headers={"Authorization": f"Bearer {live['admin']}"}).json()["data"]
    r = service.post("/v1/agents/routing/runs", json={"windowMinutes": 1440},
                     headers={"Authorization": f"Bearer {live['admin']}"})
    assert r.status_code == 200, r.text
    report = r.json()["data"]
    assert report["outcome"] in {"proposed", "no_change"}, report
    assert report["policyVersion"] == before["version"] and report["trafficByMethod"]["CARD"] >= 12

    after = live["client"].get("/v1/routing/policy", headers={"Authorization": f"Bearer {live['admin']}"}).json()["data"]
    assert after["version"] == before["version"]                   # nothing activated by the agent
    if report["outcome"] == "proposed":
        p = live["client"].get(f"/v1/routing/policies/{report['proposal']['id']}",
                               headers={"Authorization": f"Bearer {live['admin']}"}).json()["data"]
        assert p["status"] == "PROPOSED" and p["agentKeyId"] == live["key"]["id"]
        assert p["basedOnVersion"] == before["version"]


def test_copilot_answers_from_the_merchants_own_live_data(service, live):
    c, alpha = live["client"], live["alpha"]
    intents = c.get("/v1/payments/intents?limit=50", headers={"Authorization": f"Bearer {alpha}"}).json()["data"]
    target = intents[0]
    r = service.post("/v1/copilot/ask", json={"question": f"What happened to payment {target['id']}?"},
                     headers={"Authorization": f"Bearer {alpha}"})
    assert r.status_code == 200, r.text
    out = r.json()["data"]
    assert out["toolCalls"][0]["tool"] == "get_payment" and out["toolCalls"][0]["ok"] is True
    assert target["id"] in out["answer"] and target["status"] in out["answer"]

    # Another merchant asking about alpha's payment gets nothing: the tool runs with THEIR token.
    beta = _login(c, "beta@nexpay.test")
    r = service.post("/v1/copilot/ask", json={"question": f"What happened to payment {target['id']}?"},
                     headers={"Authorization": f"Bearer {beta}"})
    out = r.json()["data"]
    assert out["toolCalls"][0]["ok"] is False and "404" in out["toolCalls"][0]["error"]
    assert target["id"] not in (out["answer"] or "")
