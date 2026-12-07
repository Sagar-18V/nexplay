"""
Deterministic checks on a model's routing proposal. The model suggests; this code decides
whether the suggestion is even allowed to reach a human. Each rule is one sentence a reviewer
can verify, and every violation is fed back to the model for one more try.

  1. shape       every method, every gateway once, integers 0-100, each method sums to 100
  2. step size   no cell moves more than `maxStep` points per run (small, reversible changes)
  3. evidence    a method with fewer than `minSamples` settled attempts in the window can't change
  4. health      a gateway at or above `healthySuccessRate` (with 10+ attempts) can't go to 0:
                 that would throw away a working gateway on noise
  5. rationale   20-2000 characters, so the human approving it has something to read
"""
from app.agents.routing.model import GATEWAYS, METHODS, Grid

HEALTH_EVIDENCE = 10


def check_proposal(answer: dict, ctx: dict) -> tuple[Grid | None, list[str]]:
    """-> (weights grid if the shape is valid, violations). Empty violations = acceptable."""
    violations: list[str] = []
    limits = ctx["limits"]
    current: Grid = ctx["currentWeights"]

    rationale = answer.get("rationale")
    if not isinstance(rationale, str) or not 20 <= len(rationale.strip()) <= 2000:
        violations.append("rationale must be 20-2000 characters explaining the evidence")

    weights = answer.get("weights")
    if not isinstance(weights, dict) or set(weights) != set(METHODS):
        return None, violations + [f"weights must have exactly the methods {', '.join(METHODS)}"]
    grid: Grid = {}
    for m in METHODS:
        row = weights[m]
        if not isinstance(row, dict) or set(row) != set(GATEWAYS):
            violations.append(f"{m}: must list exactly the gateways {', '.join(GATEWAYS)}")
            continue
        if not all(isinstance(w, int) and not isinstance(w, bool) and 0 <= w <= 100 for w in row.values()):
            violations.append(f"{m}: weights must be integers 0-100")
            continue
        if sum(row.values()) != 100:
            violations.append(f"{m}: weights sum to {sum(row.values())}, must be exactly 100")
        grid[m] = dict(row)
    if len(grid) != len(METHODS):
        return None, violations

    for m in METHODS:
        info = ctx["methods"][m]
        changed = grid[m] != current[m]
        if changed and info["totalAttempts"] < limits["minSamples"]:
            violations.append(f"{m}: only {info['totalAttempts']} attempts in the window "
                              f"(need {limits['minSamples']}); leave its weights unchanged")
            continue
        for cell in info["cells"]:
            g = cell["gateway"]
            delta = grid[m][g] - current[m][g]
            if abs(delta) > limits["maxStep"]:
                violations.append(f"{m}.{g}: changes by {delta:+d}; the limit is ±{limits['maxStep']} per run")
            rate = cell["successRate"]
            if (grid[m][g] == 0 and current[m][g] > 0 and cell["attempts"] >= HEALTH_EVIDENCE
                    and rate is not None and rate >= limits["healthySuccessRate"]):
                violations.append(f"{m}.{g}: success rate {rate:.1%} is healthy; it can't be set to 0")
    return grid, violations
