"""
A plain-Python routing proposal: per method, move up to `max_step` points from the gateway
with the worst success rate to the one with the best, when the gap is at least 5 points and
both have enough traffic. It is the fake model's answer (CI, compose without a model) and a
baseline to compare a real model's proposals against.
"""
from app.agents.routing.model import METHODS, ROUTING_SCHEMA_NAME  # noqa: F401 (re-exported)

MIN_CELL_ATTEMPTS = 10
MIN_GAP = 0.05


def heuristic_proposal(ctx: dict, *, max_step: int, min_samples: int) -> dict:
    grid = {m: dict(w) for m, w in ctx["currentWeights"].items()}
    healthy = ctx["limits"]["healthySuccessRate"]
    notes = []
    for m in METHODS:
        info = ctx["methods"][m]
        if info["totalAttempts"] < min_samples:
            continue
        cells = [c for c in info["cells"] if c["attempts"] >= MIN_CELL_ATTEMPTS and c["successRate"] is not None]
        if len(cells) < 2:
            continue
        best = max(cells, key=lambda c: c["successRate"])
        losers = [c for c in cells if c["gateway"] != best["gateway"] and grid[m][c["gateway"]] > 0]
        if not losers:
            continue
        worst = min(losers, key=lambda c: c["successRate"])
        gap = best["successRate"] - worst["successRate"]
        if gap < MIN_GAP:
            continue
        floor = 1 if worst["successRate"] >= healthy else 0
        move = min(max_step, grid[m][worst["gateway"]] - floor)
        if move <= 0:
            continue
        grid[m][worst["gateway"]] -= move
        grid[m][best["gateway"]] += move
        notes.append(f"{m}: {move} points {worst['gateway']} -> {best['gateway']} "
                     f"(success {worst['successRate']:.1%} vs {best['successRate']:.1%})")
    if not notes:
        return {"decision": "no_change", "weights": ctx["currentWeights"],
                "rationale": "No method has a success-rate gap of 5+ points with enough traffic."}
    return {"decision": "propose", "weights": grid,
            "rationale": "Shift first attempts toward healthier gateways. " + "; ".join(notes) + "."}
