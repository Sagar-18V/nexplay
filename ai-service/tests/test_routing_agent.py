"""The routing-policy agent end to end against the fake Payments API: guardrails, retries
with feedback, idempotent submission, caching, and every way a run can end."""
import asyncio
import copy
import json

import pytest

from app.agents.routing.graph import RoutingLimits, build_routing_graph, run_routing_agent
from app.agents.routing.guardrails import check_proposal
from app.agents.routing.heuristic import heuristic_proposal
from app.agents.routing.model import build_context, policy_to_grid
from app.cache import Cache, MemoryBackend
from app.llm.base import CachedLLM, LLMError
from app.llm.fake import FakeLLM, ScriptedLLM
from tests.conftest import BUSY_CARD, policy, stats

LIMITS = RoutingLimits(max_step=10, min_samples=30, healthy_success_rate=0.90, max_llm_attempts=3)


def ctx(traffic=BUSY_CARD):
    return build_context(policy(), stats(traffic), max_step=10, min_samples=30, healthy=0.90)


def answer(card=None, decision="propose", rationale="StripeIn CARD success 80% vs RazorX 97% over 110 attempts"):
    grid = policy_to_grid(policy())
    if card:
        grid["CARD"] = card
    return {"decision": decision, "weights": grid, "rationale": rationale}


GOOD_CARD = {"RAZORX": 50, "STRIPEIN": 25, "PAYFLOW": 15, "SWIFTPAY": 10}


def fake_llm():
    return FakeLLM("fake", {"routing_proposal": lambda c: heuristic_proposal(c, max_step=10, min_samples=30)})


def run(llm, nexpay, *, dry_run=False, window=60):
    return asyncio.run(run_routing_agent(build_routing_graph(llm, nexpay, LIMITS), window_minutes=window,
                                         dry_run=dry_run))


# ---------------------------------------------------------------- guardrails
def test_a_sensible_proposal_passes():
    grid, violations = check_proposal(answer(GOOD_CARD), ctx())
    assert violations == [] and grid["CARD"] == GOOD_CARD


@pytest.mark.parametrize("card, rationale, expected", [
    ({"RAZORX": 70, "STRIPEIN": 5, "PAYFLOW": 15, "SWIFTPAY": 10}, None, "limit is ±10"),
    ({"RAZORX": 50, "STRIPEIN": 25, "PAYFLOW": 15, "SWIFTPAY": 11}, None, "sum to 101"),
    ({"RAZORX": 50, "STRIPEIN": 25, "PAYFLOW": 25}, None, "exactly the gateways"),
    ({"RAZORX": 50.5, "STRIPEIN": 24.5, "PAYFLOW": 15, "SWIFTPAY": 10}, None, "integers"),
    ({"RAZORX": 50, "STRIPEIN": 35, "PAYFLOW": 15, "SWIFTPAY": 0}, None, "healthy; it can't be set to 0"),
    (GOOD_CARD, "too short", "rationale"),
])
def test_guardrail_violations(card, rationale, expected):
    a = answer(card, rationale=rationale) if rationale else answer(card)
    _, violations = check_proposal(a, ctx())
    assert any(expected in v for v in violations), violations


def test_quiet_methods_cannot_change():
    a = answer(GOOD_CARD)
    a["weights"]["UPI"] = {"RAZORX": 50, "PAYFLOW": 40, "STRIPEIN": 5, "SWIFTPAY": 5}
    _, violations = check_proposal(a, ctx())
    assert violations == ["UPI: only 0 attempts in the window (need 30); leave its weights unchanged"]


def test_heuristic_moves_toward_the_healthier_gateway_within_limits():
    out = heuristic_proposal(ctx(), max_step=10, min_samples=30)
    assert out["decision"] == "propose"
    assert out["weights"]["CARD"] == {"RAZORX": 50, "STRIPEIN": 25, "PAYFLOW": 15, "SWIFTPAY": 10}
    assert check_proposal(out, ctx())[1] == []          # the fake model always passes guardrails


def test_heuristic_holds_when_the_gap_is_small():
    even = {k: (v[0], 0.95) for k, v in BUSY_CARD.items()}
    assert heuristic_proposal(ctx(even), max_step=10, min_samples=30)["decision"] == "no_change"


# ---------------------------------------------------------------- graph
def test_fake_model_run_submits_one_ordered_proposal(payments, nexpay):
    report = run(fake_llm(), nexpay)
    assert report["outcome"] == "proposed" and report["policyVersion"] == 1
    assert report["trafficByMethod"]["CARD"] == 142 and len(report["attempts"]) == 1
    (post,) = payments.posted()
    body = json.loads(post.content)
    # The API's ordered lists, in the ACTIVE policy's order, with the new numbers.
    assert body["weights"]["CARD"] == [{"gateway": "RAZORX", "weight": 50}, {"gateway": "STRIPEIN", "weight": 25},
                                       {"gateway": "PAYFLOW", "weight": 15}, {"gateway": "SWIFTPAY", "weight": 10}]
    assert body["weights"]["UPI"][0] == {"gateway": "RAZORX", "weight": 60}
    assert post.headers["idempotency-key"].startswith("routing-agent-")


def test_rerun_on_same_data_reuses_the_proposal_and_the_cached_answer(payments, nexpay, cache):
    llm = CachedLLM(fake_llm(), cache, ttl_s=60)
    first, second = run(llm, nexpay), run(llm, nexpay)
    assert second["attempts"][0]["cached"] is True
    keys = {r.headers["idempotency-key"] for r in payments.posted()}
    assert len(keys) == 1 and len(payments.proposals) == 1
    assert first["proposal"]["id"] == second["proposal"]["id"]
    # policy and stats were read from the API once; the second run hit the cache
    reads = [r.url.path for r in payments.requests if r.method == "GET"]
    assert reads == ["/v1/agent/routing/policy", "/v1/agent/routing/stats"]


def test_violations_are_fed_back_and_the_fix_is_submitted(payments, nexpay):
    bad = answer({"RAZORX": 75, "STRIPEIN": 0, "PAYFLOW": 15, "SWIFTPAY": 10})
    llm = ScriptedLLM([bad, answer(GOOD_CARD)])
    report = run(llm, nexpay)
    assert report["outcome"] == "proposed" and len(report["attempts"]) == 2
    assert report["attempts"][0]["violations"] and report["attempts"][1]["violations"] == []
    assert "previous proposal broke these rules" in llm.calls[1]["user"]
    assert "limit is ±10" in llm.calls[1]["user"]


def test_blocked_after_max_attempts_and_nothing_submitted(payments, nexpay):
    bad = answer({"RAZORX": 80, "STRIPEIN": 0, "PAYFLOW": 10, "SWIFTPAY": 10})
    report = run(ScriptedLLM([bad, bad, bad, bad]), nexpay)
    assert report["outcome"] == "blocked" and len(report["attempts"]) == 3
    assert payments.posted() == []


def test_no_change_and_unchanged_proposals_submit_nothing(payments, nexpay):
    assert run(ScriptedLLM([answer(decision="no_change")]), nexpay)["outcome"] == "no_change"
    assert run(ScriptedLLM([answer()]), nexpay)["outcome"] == "no_change"   # "propose" the same weights
    assert payments.posted() == []


def test_dry_run_returns_the_proposal_without_submitting(payments, nexpay):
    report = run(fake_llm(), nexpay, dry_run=True)
    assert report["outcome"] == "dry_run" and report["proposal"]["weights"]["CARD"][0]["weight"] == 50
    assert payments.posted() == []


def test_too_little_traffic_never_calls_the_model(payments, nexpay):
    payments.stats_doc = stats({("CARD", "RAZORX"): (5, 1.0)})
    llm = ScriptedLLM([])
    report = run(llm, nexpay)
    assert report["outcome"] == "insufficient_data" and llm.calls == []


def test_model_failure_and_api_failure_end_the_run_cleanly(payments, nexpay):
    report = run(ScriptedLLM([LLMError("Ollama unreachable")]), nexpay)
    assert report["outcome"] == "error" and "Ollama unreachable" in report["detail"]
    payments.down = True
    nexpay.cache = Cache(MemoryBackend(), "fresh:")
    report = run(fake_llm(), nexpay)
    assert report["outcome"] == "error" and "could not read routing data" in report["detail"]


def test_prompt_carries_the_data_and_the_rules(payments, nexpay):
    llm = ScriptedLLM([answer(decision="no_change")])
    run(llm, nexpay)
    (call,) = llm.calls
    data = json.loads(call["user"].split("\n\n", 1)[1])
    assert data["limits"] == {"maxStep": 10, "minSamples": 30, "healthySuccessRate": 0.9}
    assert data["methods"]["CARD"]["totalAttempts"] == 142
    assert "human" in call["system"]


def test_a_rejected_identical_proposal_is_not_reported_as_new(payments, nexpay):
    first = run(fake_llm(), nexpay)
    key = next(iter(payments.proposals))
    payments.proposals[key]["status"] = "REJECTED"          # a human said no
    nexpay.cache = Cache(MemoryBackend(), "fresh:")
    second = run(fake_llm(), nexpay)
    assert first["outcome"] == "proposed"
    assert second["outcome"] == "already_decided" and "REJECTED" in second["detail"]
