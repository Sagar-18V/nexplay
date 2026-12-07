# Gateway routing

## Weights
For each payment method, the routing policy gives each gateway a weight from 0 to 100, and the
weights for a method sum to 100. A weight is the percent of first attempts that gateway receives.
A weight of 0 means the gateway is never picked first, but it can still be used as a fallback.
Above ₹10,000 (1,000,000 paise) SwiftPay's weight is halved because its success rate drops on
large payments.

## Policy versions and approval
The weights are a versioned routing policy. Exactly one version is ACTIVE. A change starts as a
PROPOSED policy, written by an admin or by the routing-policy agent, with a rationale. Only an
ADMIN can approve it; approval makes it the next version and payments use it within about 5
seconds. A proposal written against an older version cannot be approved: it must be proposed
again against the current weights. Rolling back means restoring an older version, which creates
a new version with the old weights, so the history only moves forward.

## The routing-policy agent
The AI routing agent reads each gateway's success rate and latency per method over a recent
window and proposes new weights. Guardrails limit it to small steps (at most 10 points per gateway
per run), forbid changes to methods with too little traffic, and never let it set a healthy
gateway (90%+ success) to 0. The agent can only propose; an ADMIN approves on the Routing page.

## Reading routing stats
Routing stats show, per gateway and method, the attempts, success rate and p50/p95 latency in the
chosen window, next to the current weight. A gateway with a high weight and a falling success
rate is the usual reason to propose a change. Small samples are noisy: a gateway with 5 attempts
and 60% success is not evidence of a problem.
