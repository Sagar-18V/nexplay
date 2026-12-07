"""Shapes shared by the routing agent's prompt, heuristic and guardrails."""
METHODS = ("CARD", "UPI", "NET_BANKING", "WALLET")
GATEWAYS = ("RAZORX", "STRIPEIN", "PAYFLOW", "SWIFTPAY")
ROUTING_SCHEMA_NAME = "routing_proposal"

# What the model must return. Weights as {method: {gateway: int}}: easier for small local
# models than the API's ordered lists; the agent converts back using the active order.
ROUTING_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "weights", "rationale"],
    "properties": {
        "decision": {"type": "string", "enum": ["propose", "no_change"]},
        "weights": {
            "type": "object",
            "additionalProperties": False,
            "required": list(METHODS),
            "properties": {m: {
                "type": "object",
                "additionalProperties": False,
                "required": list(GATEWAYS),
                "properties": {g: {"type": "integer"} for g in GATEWAYS},
            } for m in METHODS},
        },
        "rationale": {"type": "string"},
    },
}

Grid = dict[str, dict[str, int]]   # method -> gateway -> weight


def policy_to_grid(policy: dict) -> Grid:
    return {m: {row["gateway"]: row["weight"] for row in rows} for m, rows in policy["weights"].items()}


def grid_to_policy_weights(grid: Grid, order_from: dict) -> dict:
    """Back to the API's ordered lists, keeping the active policy's order per method."""
    out = {}
    for m, rows in order_from["weights"].items():
        out[m] = [{"gateway": row["gateway"], "weight": grid[m][row["gateway"]]} for row in rows]
    return out


def build_context(policy: dict, stats: dict, *, max_step: int, min_samples: int, healthy: float) -> dict:
    """The data the model (and the fake model) reasons over: compact, per method."""
    weights = policy_to_grid(policy)
    methods = {}
    for m in METHODS:
        cells = [c for c in stats["cells"] if c["method"] == m]
        methods[m] = {
            "totalAttempts": sum(c["attempts"] for c in cells),
            "cells": [{"gateway": c["gateway"], "weight": weights[m][c["gateway"]], "attempts": c["attempts"],
                       "successRate": c["successRate"], "p95LatencyMs": c["p95LatencyMs"]} for c in cells],
        }
    return {"policyVersion": policy.get("version"), "windowMinutes": stats["windowMinutes"],
            "limits": {"maxStep": max_step, "minSamples": min_samples, "healthySuccessRate": healthy},
            "currentWeights": weights, "methods": methods, "feedback": []}
