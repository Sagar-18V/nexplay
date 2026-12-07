"""
Fraud flags (Phase 4) against the running stack: FraudRadar posts anomalies back, humans
review them, and nothing about a payment changes on its own.

What must hold:
  * only an ADMIN can mint a `fraud:flag` key; a key without the scope is refused
  * a flag is idempotent per (transaction, source), validated, and 404s on unknown txns
  * merchants see only their own flags; only an ADMIN reviews, once (409 the second time)
  * an agent key can't reach the review route (it needs a human's JWT)
  * flagging a transaction changes nothing about the payment
"""
import uuid

from sqlalchemy import text

from tests.contract.conftest import bearer
from tests.contract.seed import sid
from tests.contract.test_write_contract import _db

ALPHA_TXN, BETA_TXN = sid(22), sid(25)


def _key(api, token, scopes):
    return api.post("/v1/agent-keys", json={"name": f"fraudradar-{uuid.uuid4().hex[:6]}", "scopes": scopes},
                    headers=bearer(token))


def _flag(api, key, **over):
    body = {"transactionId": ALPHA_TXN, "source": f"fraudradar.iforest-{uuid.uuid4().hex[:6]}", "score": 0.97,
            "reasons": ["amount 8x merchant median", "3rd gateway attempt"], "eventId": str(uuid.uuid4())} | over
    return api.post("/v1/agent/fraud/flags", json=body, headers={"Authorization": f"Bearer {key}"})


def test_only_admins_mint_fraud_keys(api, tokens, reset_rate_limits):
    reset_rate_limits()
    r = _key(api, tokens["alpha"], ["fraud:flag"])
    assert r.status_code == 403, r.text
    assert _key(api, tokens["admin"], ["fraud:flag"]).status_code == 201


def test_flag_is_idempotent_validated_and_audited(api, tokens, reset_rate_limits):
    reset_rate_limits()
    key = _key(api, tokens["admin"], ["fraud:flag"]).json()["data"]
    source = "fraudradar.iforest-v1-" + uuid.uuid4().hex[:6]

    before = api.get(f"/v1/payments/intents/{sid(11)}", headers=bearer(tokens["alpha"])).json()["data"]
    first = _flag(api, key["key"], source=source)
    assert first.status_code == 201, first.text
    d = first.json()["data"]
    assert first.json()["replayed"] is False
    assert (d["status"], d["merchantId"], d["transactionId"], d["agentKeyId"], d["score"]) == \
        ("OPEN", sid(1), ALPHA_TXN, key["id"], 0.97)

    again = _flag(api, key["key"], source=source, score=0.5)       # re-score: same flag back
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["data"]["id"] == d["id"] and again.json()["data"]["score"] == 0.97

    assert _flag(api, key["key"], score=2).status_code == 400
    assert _flag(api, key["key"], transactionId="nope").status_code == 404
    other = _key(api, tokens["admin"], ["routing:read"]).json()["data"]
    assert _flag(api, other["key"]).status_code == 403
    assert _flag(api, "npk_000000000000_bogus").status_code == 401

    # The payment itself is untouched: flags advise, they don't act.
    after = api.get(f"/v1/payments/intents/{sid(11)}", headers=bearer(tokens["alpha"])).json()["data"]
    assert after["status"] == before["status"] and after["transactions"] == before["transactions"]

    with _db() as c:
        rows = c.execute(text('SELECT outcome, "httpStatus" FROM agent_audit_log WHERE "agentKeyId" = :k ORDER BY "createdAt"'),
                         {"k": key["id"]}).all()
    assert [(str(o), s) for o, s in rows] == [("SUCCESS", 201), ("SUCCESS", 200), ("ERROR", 400), ("ERROR", 404)]


def test_visibility_and_single_review(api, tokens, reset_rate_limits):
    reset_rate_limits()
    key = _key(api, tokens["admin"], ["fraud:flag"]).json()["data"]["key"]
    alpha_flag = _flag(api, key).json()["data"]
    beta_flag = _flag(api, key, transactionId=BETA_TXN).json()["data"]

    alpha_list = api.get("/v1/fraud/flags?status=OPEN&limit=100", headers=bearer(tokens["alpha"])).json()
    ids = {f["id"] for f in alpha_list["data"]}
    assert alpha_flag["id"] in ids and beta_flag["id"] not in ids
    assert all(f["merchantId"] == sid(1) for f in alpha_list["data"])
    view = next(f for f in alpha_list["data"] if f["id"] == alpha_flag["id"])
    assert view["transaction"] == {"id": ALPHA_TXN, "intentId": sid(11), "status": "SUCCESS", "gateway": "STRIPEIN",
                                   "amount": 50_000, "currency": "INR", "method": "UPI", "failureReason": None}
    assert api.get(f"/v1/fraud/flags/{beta_flag['id']}", headers=bearer(tokens["alpha"])).status_code == 404
    admin_ids = {f["id"] for f in api.get("/v1/fraud/flags?limit=100", headers=bearer(tokens["admin"])).json()["data"]}
    assert {alpha_flag["id"], beta_flag["id"]} <= admin_ids
    assert api.get("/v1/fraud/flags?status=MAYBE", headers=bearer(tokens["admin"])).status_code == 400

    review = f"/v1/fraud/flags/{alpha_flag['id']}/review"
    assert api.post(review, json={"decision": "CONFIRMED"}, headers=bearer(tokens["alpha"])).status_code == 403
    assert api.post(review, json={"decision": "CONFIRMED"},
                    headers={"Authorization": f"Bearer {key}"}).status_code == 401      # agent keys aren't JWTs
    assert api.post(review, json={"decision": "MAYBE"}, headers=bearer(tokens["admin"])).status_code == 400
    done = api.post(review, json={"decision": "DISMISSED", "note": "known customer"}, headers=bearer(tokens["admin"]))
    assert done.status_code == 200, done.text
    d = done.json()["data"]
    assert (d["status"], d["reviewedBy"], d["reviewNote"]) == ("DISMISSED", sid(3), "known customer")
    assert d["reviewedAt"] is not None
    twice = api.post(review, json={"decision": "CONFIRMED"}, headers=bearer(tokens["admin"]))
    assert twice.status_code == 409
    assert api.post("/v1/fraud/flags/nope/review", json={"decision": "CONFIRMED"},
                    headers=bearer(tokens["admin"])).status_code == 404


def test_outbox_lag_is_readable(api, tokens):
    r = api.get("/v1/metrics/outbox", headers=bearer(tokens["alpha"]))
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert set(d) == {"enabled", "unpublished", "oldestAgeSeconds"} and d["unpublished"] >= 0
    assert api.get("/v1/metrics/outbox").status_code == 401
