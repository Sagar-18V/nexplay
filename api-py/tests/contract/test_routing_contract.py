"""
Routing policy (Alembic 0004) against the running stack: gateway weights are data that a
human controls, and an AI agent can only PROPOSE changes.

What must hold:
  * version 1 is the old hard-coded weights; any role can read the policy and stats
  * only an ADMIN can propose, approve, reject or restore; only an ADMIN can mint routing keys
  * approval activates the next version and payments follow it (weights reach the hot path)
  * a proposal written against an older version can't be approved (no silent overwrite),
    and two concurrent approvals activate exactly one proposal
  * restore = a NEW version with old weights (history is append-only)
  * an agent with routing:propose creates PROPOSED rows only, idempotently, and can't approve

Every test that changes routing puts version-1 weights back (the `restore_v1` fixture), so
the rest of the contract suite keeps the routing it was written against.
"""
import asyncio
import copy
import uuid

import httpx
import pytest
from sqlalchemy import text

from app.services.routing import DEFAULT_WEIGHTS, weights_to_json
from tests.contract.conftest import BASE_URL, bearer
from tests.contract.seed import V1_POLICY
from tests.contract.test_write_contract import _create, _db

V1 = weights_to_json(DEFAULT_WEIGHTS)


def _weights(card: dict[str, int]) -> dict:
    doc = copy.deepcopy(V1)
    doc["CARD"] = [{"gateway": g, "weight": w} for g, w in card.items()]
    return doc


ALL_PAYFLOW = _weights({"PAYFLOW": 100, "RAZORX": 0, "STRIPEIN": 0, "SWIFTPAY": 0})


def _active(api, token) -> dict:
    r = api.get("/v1/routing/policy", headers=bearer(token))
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _propose(api, token, weights, rationale="test") -> httpx.Response:
    return api.post("/v1/routing/policies", json={"weights": weights, "rationale": rationale},
                    headers=bearer(token))


def _approve(api, token, pid) -> httpx.Response:
    return api.post(f"/v1/routing/policies/{pid}/approve", json={"note": "ok"}, headers=bearer(token))


@pytest.fixture
def restore_v1(api, tokens, reset_rate_limits):
    reset_rate_limits()
    yield
    reset_rate_limits()
    if _active(api, tokens["admin"])["weights"] != V1:
        r = api.post(f"/v1/routing/policies/{V1_POLICY}/restore", headers=bearer(tokens["admin"]))
        assert r.status_code == 201, r.text


# ---------------------------------------------------------------- reads
def test_v1_is_the_old_constants_and_anyone_can_read(api, tokens):
    for who in ("alpha", "admin"):
        p = _active(api, tokens[who])
        assert p["status"] == "ACTIVE" and p["weights"] == V1
    assert api.get("/v1/routing/policy").status_code == 401


def test_stats_cover_all_cells_with_current_weights(api, tokens):
    r = api.get("/v1/routing/stats?windowMinutes=1440", headers=bearer(tokens["alpha"]))
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["windowMinutes"] == 1440 and len(d["cells"]) == 16
    card_razorx = next(c for c in d["cells"] if c["gateway"] == "RAZORX" and c["method"] == "CARD")
    assert card_razorx["weight"] == 40
    for c in d["cells"]:
        assert c["attempts"] == c["successes"] + c["failures"]
        assert (c["successRate"] is None) == (c["attempts"] == 0)
    assert api.get("/v1/routing/stats?windowMinutes=0", headers=bearer(tokens["alpha"])).status_code == 400


# ---------------------------------------------------------------- humans
def test_only_admin_can_change_routing(api, tokens, restore_v1):
    assert _propose(api, tokens["alpha"], ALL_PAYFLOW).status_code == 403
    r = _propose(api, tokens["admin"], ALL_PAYFLOW)
    assert r.status_code == 201, r.text
    pid = r.json()["data"]["id"]
    for path in ("approve", "reject", "restore"):
        assert api.post(f"/v1/routing/policies/{pid}/{path}", headers=bearer(tokens["alpha"])).status_code == 403
    assert api.post(f"/v1/routing/policies/{pid}/reject", headers=bearer(tokens["admin"])).status_code == 200


@pytest.mark.parametrize("weights", [
    {}, _weights({"PAYFLOW": 100, "RAZORX": 1, "STRIPEIN": 0, "SWIFTPAY": 0}),
    _weights({"PAYFLOW": 100, "RAZORX": 0, "STRIPEIN": 0}), "nope",
])
def test_invalid_proposals_are_400(api, tokens, restore_v1, weights):
    assert _propose(api, tokens["admin"], weights).status_code == 400
    assert api.post("/v1/routing/policies", json={"weights": V1}, headers=bearer(tokens["admin"])).status_code == 400


def test_approval_activates_next_version_and_payments_follow_it(api, tokens, restore_v1):
    before = _active(api, tokens["admin"])
    pid = _propose(api, tokens["admin"], ALL_PAYFLOW, "RazorX CARD outage drill").json()["data"]["id"]
    assert _active(api, tokens["admin"])["version"] == before["version"]      # proposing changes nothing

    r = _approve(api, tokens["admin"], pid)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "ACTIVE" and d["version"] == before["version"] + 1 and d["decisionNote"] == "ok"
    with _db() as c:
        old = c.execute(text("SELECT status FROM routing_policies WHERE id = :id"), {"id": before["id"]}).scalar()
    assert old == "SUPERSEDED"
    assert _approve(api, tokens["admin"], pid).status_code == 409            # already ACTIVE

    # Every new CARD intent now goes to PayFlow first (the approving process drops its cache).
    ids = [_create(api, tokens["alpha"], method="CARD")["id"] for _ in range(10)]
    with _db() as c:
        gateways = c.execute(text('SELECT DISTINCT gateway FROM transactions WHERE "intentId" = ANY(:ids)'),
                             {"ids": ids}).scalars().all()
    assert gateways == ["PAYFLOW"]


def test_stale_proposal_cannot_be_approved(api, tokens, restore_v1):
    a = _propose(api, tokens["admin"], ALL_PAYFLOW, "a").json()["data"]
    b = _propose(api, tokens["admin"], _weights({"STRIPEIN": 100, "RAZORX": 0, "PAYFLOW": 0, "SWIFTPAY": 0}),
                 "b").json()["data"]
    assert a["basedOnVersion"] == b["basedOnVersion"]
    assert _approve(api, tokens["admin"], a["id"]).status_code == 200
    r = _approve(api, tokens["admin"], b["id"])
    assert r.status_code == 409 and "propose again" in r.json()["message"]


def test_concurrent_approvals_activate_exactly_one(api, tokens, restore_v1):
    ids = [_propose(api, tokens["admin"], ALL_PAYFLOW, f"race {i}").json()["data"]["id"] for i in range(4)]

    async def race():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as c:
            return await asyncio.gather(*(c.post(f"/v1/routing/policies/{pid}/approve",
                                                 headers=bearer(tokens["admin"])) for pid in ids))
    codes = sorted(r.status_code for r in asyncio.run(race()))
    assert codes == [200, 409, 409, 409], codes
    with _db() as c:
        assert c.execute(text("SELECT count(*) FROM routing_policies WHERE status = 'ACTIVE'")).scalar() == 1


def test_restore_appends_a_new_version(api, tokens, restore_v1):
    pid = _propose(api, tokens["admin"], ALL_PAYFLOW).json()["data"]["id"]
    v = _approve(api, tokens["admin"], pid).json()["data"]["version"]
    r = api.post(f"/v1/routing/policies/{V1_POLICY}/restore", json={"note": "rollback"},
                 headers=bearer(tokens["admin"]))
    assert r.status_code == 201, r.text
    d = r.json()["data"]
    assert d["version"] == v + 1 and d["weights"] == V1 and d["restoredFrom"] == V1_POLICY
    assert api.post(f"/v1/routing/policies/{d['id']}/restore", headers=bearer(tokens["admin"])).status_code == 409
    rejected = _propose(api, tokens["admin"], ALL_PAYFLOW).json()["data"]["id"]
    api.post(f"/v1/routing/policies/{rejected}/reject", headers=bearer(tokens["admin"]))
    assert api.post(f"/v1/routing/policies/{rejected}/restore", headers=bearer(tokens["admin"])).status_code == 409
    listed = api.get("/v1/routing/policies?status=SUPERSEDED", headers=bearer(tokens["admin"])).json()
    assert all(p["status"] == "SUPERSEDED" for p in listed["data"]) and listed["meta"]["total"] >= 2


# ---------------------------------------------------------------- agents
def _key(api, token, scopes) -> httpx.Response:
    return api.post("/v1/agent-keys", json={"name": "routing-agent", "scopes": scopes}, headers=bearer(token))


def test_only_admin_can_mint_routing_keys(api, tokens):
    assert _key(api, tokens["alpha"], ["routing:read"]).status_code == 403
    assert _key(api, tokens["alpha"], ["payments:read", "routing:propose"]).status_code == 403
    assert _key(api, tokens["admin"], ["routing:read", "routing:propose"]).status_code == 201


def test_agent_can_read_and_propose_but_never_approve(api, tokens, restore_v1):
    reader = _key(api, tokens["admin"], ["routing:read"]).json()["data"]["key"]
    agent = _key(api, tokens["admin"], ["routing:read", "routing:propose"]).json()["data"]
    auth = {"Authorization": f"Bearer {agent['key']}"}

    assert api.get("/v1/agent/routing/policy", headers=auth).json()["data"]["weights"] == V1
    assert len(api.get("/v1/agent/routing/stats?windowMinutes=30", headers=auth).json()["data"]["cells"]) == 16

    body = {"weights": ALL_PAYFLOW, "rationale": "PayFlow CARD success rate is 6 points higher this hour"}
    no_scope = api.post("/v1/agent/routing/proposals", json=body,
                        headers={"Authorization": f"Bearer {reader}", "Idempotency-Key": "x"})
    assert no_scope.status_code == 403
    assert api.post("/v1/agent/routing/proposals", json=body, headers=auth).status_code == 400   # no key

    idem = {**auth, "Idempotency-Key": f"rp-{uuid.uuid4().hex[:8]}"}
    first = api.post("/v1/agent/routing/proposals", json=body, headers=idem)
    assert first.status_code == 202, first.text
    d = first.json()["data"]
    assert d["status"] == "PROPOSED" and d["agentKeyId"] == agent["id"] and d["replayed"] is False
    again = api.post("/v1/agent/routing/proposals", json=body, headers=idem)
    assert again.status_code == 200 and again.json()["data"]["id"] == d["id"] and again.json()["data"]["replayed"]

    assert _active(api, tokens["admin"])["weights"] == V1                                   # nothing changed
    assert api.post(f"/v1/routing/policies/{d['id']}/approve", headers=auth).status_code == 401   # not a JWT
    with _db() as c:
        tools = c.execute(text('SELECT tool, outcome FROM agent_audit_log WHERE "agentKeyId" = :k'),
                          {"k": agent["id"]}).all()
    assert ("propose_routing_policy", "SUCCESS") in [(t, o) for t, o in tools]

    bad = api.post("/v1/agent/routing/proposals", json={**body, "weights": {}},
                   headers={**auth, "Idempotency-Key": f"rp-{uuid.uuid4().hex[:8]}"})
    assert bad.status_code == 400
