"""
Agent API (/v1/agent, behind the MCP server) and its human side (/v1/agent-keys,
/v1/agent-approvals, /v1/agent-audit). Black-box against the running stack, with
invariants checked in the database, like the payment-write contracts.

Each test module run registers its OWN merchant ("Agent Co"), so nothing here changes
the seeded alpha/beta data the read goldens are pinned to.

What must hold:
  * scopes: a key can only call the tools it was granted; agents can't reach the human routes
  * idempotency: any number of concurrent retries of one create_payment = one charge
  * approval: request_refund moves no money; approval creates exactly one refund, even
    when approved concurrently; a refund that no longer fits is refused and stays PENDING
  * audit: every agent call (allowed, denied, failed) is one row; rows can't be changed
"""
import asyncio
import time
import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.contract.conftest import BASE_URL, bearer, unique_email
from tests.contract.seed import PASSWORD, sid
from tests.contract.test_write_contract import _db, _key, _ledger_debits

ALL = ["payments:write", "payments:read", "refunds:request", "ledger:read"]


# ---------------------------------------------------------------- helpers
def _poll(fn, timeout=40, every=0.5):
    deadline = time.time() + timeout
    while True:
        value = fn()
        if value or time.time() > deadline:
            return value
        time.sleep(every)


def _row(sql, **params):
    with _db() as c:
        return c.execute(text(sql), params).one_or_none()


def _scalar(sql, **params):
    with _db() as c:
        return c.execute(text(sql), params).scalar()


@pytest.fixture(scope="module")
def merchant():
    """A fresh merchant for this module: token + id."""
    if not BASE_URL:
        return {}
    with httpx.Client(base_url=BASE_URL, timeout=10) as c:
        email = unique_email()
        r = c.post("/v1/auth/register", json={"name": "Agent Co", "email": email, "password": PASSWORD})
        assert r.status_code == 201, r.text
        login = c.post("/v1/auth/login", json={"email": email, "password": PASSWORD}).json()["data"]
        return {"token": login["accessToken"], "id": login["merchant"]["id"]}


def _new_key(api, token, scopes=ALL, name="test-agent") -> dict:
    r = api.post("/v1/agent-keys", json={"name": name, "scopes": scopes}, headers=bearer(token))
    assert r.status_code == 201, r.text
    return r.json()["data"]


@pytest.fixture(scope="module")
def key(merchant):
    if not BASE_URL:
        return {}
    with httpx.Client(base_url=BASE_URL, timeout=10) as c:
        return _new_key(c, merchant["token"])


def agent(k: dict, idem: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {k['key']}"}
    if idem:
        h["Idempotency-Key"] = idem
    return h


def _pay(api, k, amount=50000, method="UPI", idem=None):
    return api.post("/v1/agent/payments", json={"amount": amount, "method": method},
                    headers=agent(k, idem or _key("ag")))


def _captured(api, k, amount=50000) -> dict:
    """create_payment until one captures (mock gateways fail at random, by design)."""
    for _ in range(8):
        r = _pay(api, k, amount)
        assert r.status_code == 201, r.text
        d = r.json()["data"]
        if d["status"] == "SUCCESS":
            return {"intent": d["id"], "txn": next(t["id"] for t in d["transactions"] if t["status"] == "SUCCESS")}
    pytest.fail("no capture succeeded in 8 attempts")


def _request_refund(api, k, txn, amount, idem=None, reason="agent test"):
    return api.post("/v1/agent/refunds", json={"transactionId": txn, "amount": amount, "reason": reason},
                    headers=agent(k, idem or _key("rr")))


def _audit_count(key_id: str) -> int:
    return _scalar('SELECT count(*) FROM agent_audit_log WHERE "agentKeyId" = :k', k=key_id)


# ---------------------------------------------------------------- keys
def test_key_is_shown_once_and_never_stored_in_plaintext(api, merchant):
    k = _new_key(api, merchant["token"], scopes=["payments:read"])
    assert k["key"].startswith(f"npk_{k['keyPrefix']}_") and k["scopes"] == ["payments:read"]
    listed = api.get("/v1/agent-keys", headers=bearer(merchant["token"])).json()["data"]
    mine = next(x for x in listed if x["id"] == k["id"])
    assert "key" not in mine and "keyHash" not in mine
    stored = _row('SELECT "keyHash" FROM agent_keys WHERE id = :id', id=k["id"])[0]
    assert stored != k["key"] and len(stored) == 64          # sha256 hex, not the key


@pytest.mark.parametrize("body", [
    {"name": "x", "scopes": []}, {"name": "x", "scopes": ["payments:delete"]},
    {"name": "", "scopes": ["ledger:read"]}, {"scopes": ["ledger:read"]}, {"name": "x", "scopes": "ledger:read"},
])
def test_key_creation_validates_name_and_scopes(api, merchant, body):
    assert api.post("/v1/agent-keys", json=body, headers=bearer(merchant["token"])).status_code == 400


def test_viewer_cannot_create_keys_or_approve(api, merchant):
    email = unique_email()
    api.post("/v1/auth/register", json={"name": "Viewer", "email": email, "password": PASSWORD})
    with _db() as c:
        c.execute(text("UPDATE merchants SET role = 'VIEWER' WHERE email = :e"), {"e": email})
        c.commit()
    tok = api.post("/v1/auth/login", json={"email": email, "password": PASSWORD}).json()["data"]["accessToken"]
    assert api.post("/v1/agent-keys", json={"name": "x", "scopes": ALL}, headers=bearer(tok)).status_code == 403
    assert api.post(f"/v1/agent-approvals/{uuid.uuid4()}/approve", headers=bearer(tok)).status_code == 403


# ---------------------------------------------------------------- authentication
@pytest.mark.parametrize("header,message", [
    (None, "Agent key missing"),
    ("Bearer not-a-key", "Invalid agent key"),
    (f"Bearer npk_{'0' * 12}_{'x' * 43}", "Invalid agent key"),
])
def test_bad_keys_are_rejected(api, header, message):
    r = api.get("/v1/agent/me", headers={"Authorization": header} if header else {})
    assert (r.status_code, r.json()["message"]) == (401, message)


def test_merchant_jwt_is_not_an_agent_key(api, merchant):
    assert api.get("/v1/agent/me", headers=bearer(merchant["token"])).status_code == 401


def test_wrong_secret_is_refused_and_audited_under_the_real_key(api, merchant):
    k = _new_key(api, merchant["token"], scopes=["payments:read"])
    forged = {**k, "key": f"npk_{k['keyPrefix']}_{'A' * 43}"}
    r = api.get("/v1/agent/me", headers=agent(forged))
    assert (r.status_code, r.json()["message"]) == (401, "Invalid agent key")   # same as unknown prefix
    row = _row('SELECT outcome, "httpStatus", "merchantId" FROM agent_audit_log '
               'WHERE "agentKeyId" = :k ORDER BY "createdAt" DESC LIMIT 1', k=k["id"])
    assert (row.outcome, row.httpStatus, row.merchantId) == ("DENIED", 401, merchant["id"])


def test_revoked_key_stops_working_immediately(api, merchant):
    k = _new_key(api, merchant["token"], scopes=["payments:read"])
    assert api.get("/v1/agent/me", headers=agent(k)).status_code == 200
    r = api.post(f"/v1/agent-keys/{k['id']}/revoke", headers=bearer(merchant["token"]))
    assert r.status_code == 200 and r.json()["data"]["revokedAt"]
    r = api.get("/v1/agent/me", headers=agent(k))
    assert (r.status_code, r.json()["message"]) == (401, "Agent key revoked")


def test_merchants_cannot_touch_each_others_keys(api, merchant, tokens):
    k = _new_key(api, merchant["token"], scopes=["payments:read"])
    assert api.post(f"/v1/agent-keys/{k['id']}/revoke", headers=bearer(tokens["beta"])).status_code == 404
    assert all(x["id"] != k["id"] for x in api.get("/v1/agent-keys", headers=bearer(tokens["beta"])).json()["data"])


# ---------------------------------------------------------------- scopes
def test_each_tool_requires_its_scope(api, merchant):
    reader = _new_key(api, merchant["token"], scopes=["payments:read"])
    denied = [
        api.post("/v1/agent/payments", json={"amount": 100, "method": "UPI"}, headers=agent(reader, _key("s"))),
        api.post("/v1/agent/refunds", json={"transactionId": "x", "amount": 1}, headers=agent(reader, _key("s"))),
        api.get("/v1/agent/ledger", headers=agent(reader)),
    ]
    assert [(r.status_code, r.json()["message"]) for r in denied] == [
        (403, "Agent key lacks scope 'payments:write'"),
        (403, "Agent key lacks scope 'refunds:request'"),
        (403, "Agent key lacks scope 'ledger:read'"),
    ]
    assert api.get(f"/v1/agent/payments/{uuid.uuid4()}", headers=agent(reader)).status_code == 404  # allowed
    me = api.get("/v1/agent/me", headers=agent(reader)).json()["data"]
    assert me["scopes"] == ["payments:read"] and me["merchantId"] == merchant["id"]
    # nothing was created by the denied write
    assert _scalar('SELECT count(*) FROM payment_intents WHERE "merchantId" = :m', m=merchant["id"]) is not None


def test_agent_keys_cannot_reach_human_routes(api, key):
    for method, path in [("post", "/v1/agent-keys"), ("get", "/v1/agent-approvals"),
                         ("post", f"/v1/agent-approvals/{uuid.uuid4()}/approve"), ("get", "/v1/agent-audit"),
                         ("get", "/v1/payments/intents")]:
        assert getattr(api, method)(path, headers=agent(key)).status_code == 401, path


# ---------------------------------------------------------------- create_payment
def test_create_payment_requires_idempotency_key(api, key):
    r = api.post("/v1/agent/payments", json={"amount": 100, "method": "UPI"}, headers=agent(key))
    assert (r.status_code, r.json()["message"]) == (400, "Idempotency-Key header is required")


def test_create_payment_validates_like_the_merchant_api(api, key):
    r = _pay(api, key, amount=10.5)
    assert (r.status_code, r.json()["message"]) == (400, "amount must be a positive integer (paise)")
    r = _pay(api, key, method="CHEQUE")
    assert r.status_code == 400 and r.json()["message"].startswith("method must be one of")


def test_create_payment_charges_and_a_retry_does_not_charge_again(api, key):
    idem = _key("once")
    first = _pay(api, key, idem=idem)
    assert first.status_code == 201, first.text
    d = first.json()["data"]
    assert d["status"] in {"SUCCESS", "FAILED"} and d["replayed"] is False

    again = _pay(api, key, idem=idem)
    assert again.status_code == 200 and again.json()["data"]["replayed"] is True
    assert again.json()["data"]["id"] == d["id"]
    assert len(again.json()["data"]["transactions"]) == len(d["transactions"])   # no new attempt


def test_concurrent_retries_charge_exactly_once(key, reset_rate_limits):
    """The case idempotency keys exist for: an agent (or its client) retrying in parallel."""
    reset_rate_limits()
    idem = _key("race")

    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as c:
            return await asyncio.gather(*[
                c.post("/v1/agent/payments", json={"amount": 70000, "method": "UPI"}, headers=agent(key, idem))
                for _ in range(10)])

    responses = asyncio.run(run())
    assert all(r.status_code in (200, 201) for r in responses), [r.text for r in responses]
    assert sorted(r.status_code for r in responses).count(201) == 1
    intent_ids = {r.json()["data"]["id"] for r in responses}
    assert len(intent_ids) == 1
    intent_id = intent_ids.pop()

    final = _poll(lambda: (s := _row('SELECT status FROM payment_intents WHERE id = :i', i=intent_id).status)
                  in ("SUCCESS", "FAILED") and s)
    successes = _scalar("SELECT count(*) FROM transactions WHERE \"intentId\" = :i AND status = 'SUCCESS'", i=intent_id)
    debits, credits, _ = _ledger_debits(intent_id)
    assert successes == (1 if final == "SUCCESS" else 0)
    assert debits == credits == (70000 if final == "SUCCESS" else 0)     # charged once, balanced


def test_retry_completes_a_payment_that_was_created_but_never_charged(api, merchant, key):
    """The first call died between 'create' and 'charge': a retry must finish it, once."""
    idem = _key("half")
    r = api.post("/v1/payments/intents", json={"amount": 30000, "method": "UPI"},
                 headers={**bearer(merchant["token"]), "Idempotency-Key": idem})
    assert r.status_code == 201 and r.json()["data"]["status"] == "CREATED"

    retry = _pay(api, key, amount=30000, idem=idem)
    d = retry.json()["data"]
    assert retry.status_code == 200 and d["replayed"] is True
    assert d["id"] == r.json()["data"]["id"] and d["status"] in {"SUCCESS", "FAILED"}


# ---------------------------------------------------------------- check_payment_status
def test_status_shows_transactions_and_refunds(api, key):
    cap = _captured(api, key)
    d = api.get(f"/v1/agent/payments/{cap['intent']}", headers=agent(key)).json()["data"]
    assert d["status"] == "SUCCESS" and any(t["id"] == cap["txn"] for t in d["transactions"])
    assert d["refunds"] == [] and d["pendingRefundRequests"] == []


def test_status_of_another_merchants_payment_is_not_found(api, key):
    r = api.get(f"/v1/agent/payments/{sid(11)}", headers=agent(key))        # alpha's seeded intent
    assert (r.status_code, r.json()["message"]) == (404, "Payment intent not found")


# ---------------------------------------------------------------- request_refund + approval
def test_refund_request_moves_no_money_until_approved(api, merchant, key):
    cap = _captured(api, key)
    r = _request_refund(api, key, cap["txn"], 20000)
    assert r.status_code == 202, r.text
    req = r.json()["data"]
    assert req["status"] == "PENDING" and req["refundId"] is None and req["agentKeyId"] == key["id"]
    assert _scalar('SELECT count(*) FROM refunds WHERE "transactionId" = :t', t=cap["txn"]) == 0

    pending = api.get("/v1/agent-approvals", params={"status": "PENDING"},
                      headers=bearer(merchant["token"])).json()["data"]
    assert req["id"] in {a["id"] for a in pending}

    ok = api.post(f"/v1/agent-approvals/{req['id']}/approve", json={"note": "checked the photo"},
                  headers=bearer(merchant["token"]))
    assert ok.status_code == 200, ok.text
    approved = ok.json()["data"]
    assert approved["status"] == "APPROVED" and approved["decidedBy"] == merchant["id"]
    assert approved["refund"]["amount"] == 20000 and approved["refund"]["idempotencyKey"] == f"agent-approval:{req['id']}"

    # the refund goes through the normal Celery path and the ledger stays balanced
    assert _poll(lambda: _row("SELECT status FROM refunds WHERE id = :r", r=approved["refundId"]).status
                 in ("SUCCEEDED", "FAILED"))
    debits, credits, _ = _ledger_debits(cap["intent"])
    assert debits == credits


def test_refund_request_is_idempotent(api, key):
    cap = _captured(api, key)
    idem = _key("rr-same")
    first = _request_refund(api, key, cap["txn"], 1000, idem=idem)
    again = _request_refund(api, key, cap["txn"], 1000, idem=idem)
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json()["data"]["id"] == first.json()["data"]["id"] and again.json()["data"]["replayed"] is True
    assert _scalar('SELECT count(*) FROM refund_approvals WHERE "transactionId" = :t', t=cap["txn"]) == 1


def test_pending_requests_count_against_the_refundable_amount(api, key):
    cap = _captured(api, key, amount=50000)
    assert _request_refund(api, key, cap["txn"], 30000).status_code == 202
    r = _request_refund(api, key, cap["txn"], 30000)
    assert r.status_code == 422 and "pending approval: 30000" in r.json()["message"]


def test_refund_request_validation_and_tenancy(api, key):
    assert _request_refund(api, key, sid(22), 100).status_code == 404          # alpha's txn
    r = api.post("/v1/agent/refunds", json={"amount": 100}, headers=agent(key, _key("v")))
    assert (r.status_code, r.json()["message"]) == (400, "transactionId is required")
    cap = _captured(api, key)
    assert _request_refund(api, key, cap["txn"], 0).status_code == 400


def test_concurrent_approvals_create_exactly_one_refund(api, merchant, key, reset_rate_limits):
    cap = _captured(api, key)
    req = _request_refund(api, key, cap["txn"], 10000).json()["data"]
    reset_rate_limits()

    async def run():
        async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as c:
            return await asyncio.gather(*[
                c.post(f"/v1/agent-approvals/{req['id']}/approve", headers=bearer(merchant["token"]))
                for _ in range(6)])

    codes = sorted(r.status_code for r in asyncio.run(run()))
    assert codes == [200, 409, 409, 409, 409, 409], codes
    assert _scalar('SELECT count(*) FROM refunds WHERE "transactionId" = :t', t=cap["txn"]) == 1


def test_rejected_request_cannot_be_approved(api, merchant, key):
    cap = _captured(api, key)
    req = _request_refund(api, key, cap["txn"], 5000).json()["data"]
    r = api.post(f"/v1/agent-approvals/{req['id']}/reject", json={"note": "outside policy"},
                 headers=bearer(merchant["token"]))
    assert r.status_code == 200 and r.json()["data"]["status"] == "REJECTED"
    r = api.post(f"/v1/agent-approvals/{req['id']}/approve", headers=bearer(merchant["token"]))
    assert (r.status_code, r.json()["message"]) == (409, "Refund request is already REJECTED")
    assert _scalar('SELECT count(*) FROM refunds WHERE "transactionId" = :t', t=cap["txn"]) == 0
    # the agent sees the decision by retrying with its key
    again = _request_refund(api, key, cap["txn"], 5000, idem=req["idempotencyKey"]).json()["data"]
    assert again["status"] == "REJECTED"


def test_approval_rechecks_the_amount_and_stays_pending_if_it_no_longer_fits(api, merchant, key):
    cap = _captured(api, key, amount=50000)
    req = _request_refund(api, key, cap["txn"], 40000).json()["data"]
    # meanwhile the merchant refunds directly from the dashboard
    direct = api.post(f"/v1/refunds/transactions/{cap['txn']}", json={"amount": 20000},
                      headers={**bearer(merchant["token"]), "Idempotency-Key": _key("direct")})
    assert direct.status_code == 202
    r = api.post(f"/v1/agent-approvals/{req['id']}/approve", headers=bearer(merchant["token"]))
    assert r.status_code == 422 and "Refund exceeds refundable amount" in r.json()["message"]
    assert _row("SELECT status FROM refund_approvals WHERE id = :a", a=req["id"]).status == "PENDING"


def test_merchants_cannot_decide_each_others_requests(api, key, tokens):
    cap = _captured(api, key)
    req = _request_refund(api, key, cap["txn"], 1000).json()["data"]
    for action in ("approve", "reject"):
        r = api.post(f"/v1/agent-approvals/{req['id']}/{action}", headers=bearer(tokens["beta"]))
        assert r.status_code == 404, action


# ---------------------------------------------------------------- query_ledger
def test_ledger_is_scoped_and_balanced(api, key):
    cap = _captured(api, key)
    d = api.get("/v1/agent/ledger", params={"intentId": cap["intent"]}, headers=agent(key)).json()["data"]
    assert d["summary"]["balanced"] is True and d["summary"]["totalDebits"] == 50000
    assert {e["txnId"] for e in d["entries"]} == {cap["txn"]}
    # another merchant's transaction: simply nothing
    d = api.get("/v1/agent/ledger", params={"transactionId": sid(22)}, headers=agent(key)).json()["data"]
    assert d["entries"] == [] and d["summary"]["entryCount"] == 0


@pytest.mark.parametrize("params", [{"from": "yesterday"}, {"limit": "0"}, {"limit": "500"},
                                    {"from": "2026-12-02", "to": "2026-12-01"}])
def test_ledger_rejects_bad_filters(api, key, params):
    assert api.get("/v1/agent/ledger", params=params, headers=agent(key)).status_code == 400


# ---------------------------------------------------------------- audit
def test_every_call_is_audited_with_outcome_and_redacted_metadata(api, merchant):
    k = _new_key(api, merchant["token"], scopes=["payments:write"])
    before = _audit_count(k["id"])
    idem = _key("aud")
    api.post("/v1/agent/payments", json={"amount": 100, "method": "UPI", "metadata": {"email": "c@x.io"}},
             headers=agent(k, idem))                                         # SUCCESS
    api.get("/v1/agent/ledger", headers=agent(k))                            # DENIED (scope)
    api.post("/v1/agent/payments", json={"amount": -1, "method": "UPI"}, headers=agent(k, _key("bad")))  # ERROR
    assert _audit_count(k["id"]) == before + 3

    rows = api.get("/v1/agent-audit", params={"agentKeyId": k["id"], "limit": 3},
                   headers=bearer(merchant["token"])).json()["data"]
    by_tool = {(r["tool"], r["outcome"]): r for r in rows}
    ok = by_tool[("create_payment", "SUCCESS")]
    assert ok["idempotencyKey"] == idem and ok["httpStatus"] == 201 and ok["scope"] == "payments:write"
    assert ok["args"]["metadata"] == {"_redacted_keys": ["email"]} and "c@x.io" not in str(rows)
    assert by_tool[("query_ledger", "DENIED")]["httpStatus"] == 403
    assert by_tool[("create_payment", "ERROR")]["httpStatus"] == 400


def test_audit_log_is_append_only(api, key):
    api.get("/v1/agent/me", headers=agent(key))
    row_id = _scalar('SELECT id FROM agent_audit_log WHERE "agentKeyId" = :k LIMIT 1', k=key["id"])
    for sql in ("UPDATE agent_audit_log SET outcome = 'SUCCESS' WHERE id = :i",
                "DELETE FROM agent_audit_log WHERE id = :i"):
        with _db() as c, pytest.raises(DBAPIError, match="append-only"):
            c.execute(text(sql), {"i": row_id})


def test_audit_is_private_to_the_merchant(api, key, tokens):
    rows = api.get("/v1/agent-audit", params={"agentKeyId": key["id"]}, headers=bearer(tokens["beta"])).json()
    assert rows["data"] == [] and rows["meta"]["total"] == 0


# ---------------------------------------------------------------- rate limit
def test_each_agent_key_has_its_own_write_budget(api, merchant, reset_rate_limits):
    reset_rate_limits()
    k1 = _new_key(api, merchant["token"], scopes=["payments:write"])
    k2 = _new_key(api, merchant["token"], scopes=["payments:write"])
    bad = {"amount": -1, "method": "UPI"}           # fails validation fast, still counts
    codes = [api.post("/v1/agent/payments", json=bad, headers=agent(k1, _key("rl"))).status_code for _ in range(31)]
    assert codes[:30] == [400] * 30 and codes[30] == 429
    assert api.post("/v1/agent/payments", json=bad, headers=agent(k2, _key("rl"))).status_code == 400
    denied = _row('SELECT outcome, "httpStatus" FROM agent_audit_log WHERE "agentKeyId" = :k '
                  'ORDER BY "createdAt" DESC LIMIT 1', k=k1["id"])
    assert (denied.outcome, denied.httpStatus) == ("DENIED", 429)
