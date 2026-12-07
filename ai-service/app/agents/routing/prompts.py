"""Prompts for the routing-policy agent. The data goes in as JSON; the rules are stated once."""
import json

SYSTEM = """\
You tune payment-gateway routing weights for NexPay, a payment orchestrator. For each payment
method, the weights (integers, summing to 100) are the percent of FIRST attempts each gateway
gets; a failed attempt falls back to other gateways, so a bad first pick costs latency and
sometimes the payment.

You receive success rate and p95 latency per gateway and method over a recent window, and
the current weights. Propose new weights only where the data clearly supports it:
- prefer gateways with higher success rate; use latency as a tie-breaker;
- change no gateway by more than limits.maxStep points;
- leave a method unchanged if its totalAttempts is below limits.minSamples;
- never set a gateway whose success rate is at or above limits.healthySuccessRate to 0;
- every method must list all four gateways, and each method must sum to exactly 100.
If nothing clearly needs to change, answer decision "no_change" with the current weights.
Your proposal goes to a human for approval; the rationale is what they read, so cite the
numbers (success rates, attempts) behind each change."""


def user_prompt(ctx: dict) -> str:
    parts = [f"Routing data (policy version {ctx['policyVersion']}, last {ctx['windowMinutes']} minutes):",
             json.dumps({k: ctx[k] for k in ("limits", "currentWeights", "methods")}, indent=1)]
    if ctx["feedback"]:
        parts += ["Your previous proposal broke these rules. Fix them and answer again:",
                  "\n".join(f"- {v}" for v in ctx["feedback"])]
    return "\n\n".join(parts)
