"""
The routing-policy agent as a LangGraph state machine.

    load ──► (not enough traffic?) ──► END: insufficient_data
      │
      ▼
    propose (LLM, JSON schema) ──► check (guardrails) ──► changed & clean ──► submit ──► END: proposed
      ▲                               │                ──► "no_change"    ──► END: no_change
      └──── violations fed back ◄─────┘  (up to ROUTING_MAX_LLM_ATTEMPTS, then END: blocked)

Why a graph and not one prompt: each box is a step you can test and log on its own; the
model only does the part that needs judgment (propose), and plain code does everything that
must be right every time (fetch, validate, submit). Submission creates a PROPOSED policy:
routing changes only when an ADMIN approves it in NexPay.

The submit step's Idempotency-Key is a hash of (base version, weights), so re-running the
agent on the same data returns the existing proposal instead of filing a duplicate.
"""
import time
from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agents.routing.guardrails import check_proposal
from app.agents.routing.model import (
    METHODS, ROUTING_SCHEMA, ROUTING_SCHEMA_NAME, build_context, grid_to_policy_weights,
)
from app.agents.routing.prompts import SYSTEM, user_prompt
from app.cache import cache_key
from app.llm import LLM, LLMError
from app.nexpay import NexPayAgent, NexPayError


@dataclass(frozen=True)
class RoutingLimits:
    max_step: int = 10
    min_samples: int = 30
    healthy_success_rate: float = 0.90
    max_llm_attempts: int = 3


class RoutingState(TypedDict, total=False):
    window_minutes: int
    dry_run: bool
    policy: dict
    ctx: dict
    attempts: list[dict]      # one record per LLM call: answer summary, violations, cached, ms
    grid: dict | None
    answer: dict | None
    outcome: str              # proposed | already_decided | dry_run | no_change | insufficient_data | blocked | error
    detail: str
    proposal: dict | None


def build_routing_graph(llm: LLM, nexpay: NexPayAgent, limits: RoutingLimits):
    async def load(state: RoutingState) -> RoutingState:
        try:
            policy = await nexpay.routing_policy()
            stats = await nexpay.routing_stats(state["window_minutes"])
        except NexPayError as exc:
            return {"outcome": "error", "detail": f"could not read routing data: {exc.message}"}
        ctx = build_context(policy, stats, max_step=limits.max_step, min_samples=limits.min_samples,
                            healthy=limits.healthy_success_rate)
        if all(ctx["methods"][m]["totalAttempts"] < limits.min_samples for m in METHODS):
            return {"policy": policy, "ctx": ctx, "attempts": [], "outcome": "insufficient_data",
                    "detail": f"no method has {limits.min_samples}+ settled attempts in the last "
                              f"{state['window_minutes']} minutes; the model was not called"}
        return {"policy": policy, "ctx": ctx, "attempts": []}

    async def propose(state: RoutingState) -> RoutingState:
        ctx = state["ctx"]
        started = time.perf_counter()
        try:
            result = await llm.complete_json(system=SYSTEM, user=user_prompt(ctx), schema=ROUTING_SCHEMA,
                                             schema_name=ROUTING_SCHEMA_NAME, context=ctx)
        except LLMError as exc:
            return {"outcome": "error", "detail": f"LLM failed: {exc}",
                    "attempts": state["attempts"] + [{"error": str(exc)}]}
        record = {"provider": result.provider, "model": result.model, "cached": result.cached,
                  "ms": round((time.perf_counter() - started) * 1000), "usage": result.usage,
                  "decision": result.data.get("decision")}
        return {"answer": result.data, "attempts": state["attempts"] + [record]}

    async def check(state: RoutingState) -> RoutingState:
        answer, ctx = state["answer"], state["ctx"]
        if answer.get("decision") == "no_change":
            return {"outcome": "no_change", "detail": str(answer.get("rationale", ""))[:2000]}
        grid, violations = check_proposal(answer, ctx)
        attempts = state["attempts"][:-1] + [{**state["attempts"][-1], "violations": violations}]
        if violations:
            if len(attempts) >= limits.max_llm_attempts:
                return {"attempts": attempts, "outcome": "blocked",
                        "detail": f"guardrails rejected {len(attempts)} proposals; nothing was submitted"}
            return {"attempts": attempts, "ctx": {**ctx, "feedback": violations}}
        if grid == ctx["currentWeights"]:
            return {"attempts": attempts, "outcome": "no_change", "detail": "proposal equals the current weights"}
        return {"attempts": attempts, "grid": grid}

    async def submit(state: RoutingState) -> RoutingState:
        weights = grid_to_policy_weights(state["grid"], state["policy"])
        rationale = state["answer"]["rationale"].strip()
        if state.get("dry_run"):
            return {"outcome": "dry_run", "detail": "proposal passed guardrails; not submitted (dry run)",
                    "proposal": {"weights": weights, "rationale": rationale}}
        key = "routing-agent-" + cache_key(state["policy"].get("version"), weights)[:32]
        try:
            proposal = await nexpay.propose_routing(weights=weights, rationale=rationale, idempotency_key=key)
        except NexPayError as exc:
            return {"outcome": "error", "detail": f"NexPay refused the proposal: {exc.message}"}
        if proposal.get("replayed") and proposal.get("status") != "PROPOSED":
            # Same base version + same weights as a proposal a human already decided on.
            return {"outcome": "already_decided", "proposal": proposal,
                    "detail": f"an identical proposal was already {proposal.get('status')}; not re-filed"}
        return {"outcome": "proposed", "proposal": proposal,
                "detail": "submitted; an ADMIN must approve it before routing changes"}

    def after_load(state: RoutingState) -> str:
        return END if state.get("outcome") else "propose"

    def after_propose(state: RoutingState) -> str:
        return END if state.get("outcome") else "check"

    def after_check(state: RoutingState) -> str:
        if state.get("outcome"):
            return END
        return "submit" if state.get("grid") else "propose"

    g = StateGraph(RoutingState)
    g.add_node("load", load)
    g.add_node("propose", propose)
    g.add_node("check", check)
    g.add_node("submit", submit)
    g.add_edge(START, "load")
    g.add_conditional_edges("load", after_load, ["propose", END])
    g.add_conditional_edges("propose", after_propose, ["check", END])
    g.add_conditional_edges("check", after_check, ["submit", "propose", END])
    g.add_edge("submit", END)
    return g.compile()


async def run_routing_agent(graph, *, window_minutes: int, dry_run: bool) -> dict[str, Any]:
    started = time.perf_counter()
    final: RoutingState = await graph.ainvoke({"window_minutes": window_minutes, "dry_run": dry_run})
    ctx = final.get("ctx") or {}
    return {
        "outcome": final.get("outcome", "error"),
        "detail": final.get("detail"),
        "windowMinutes": window_minutes,
        "dryRun": dry_run,
        "policyVersion": ctx.get("policyVersion"),
        "trafficByMethod": {m: v["totalAttempts"] for m, v in ctx.get("methods", {}).items()},
        "attempts": final.get("attempts", []),
        "proposal": final.get("proposal"),
        "durationMs": round((time.perf_counter() - started) * 1000),
    }
