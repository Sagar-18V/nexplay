# Refunds

## Making a refund
A refund is made against a successful transaction (not the intent), for the full amount or part of
it. The total of all refunds on a transaction can never exceed the captured amount; NexPay checks
this under a row lock, so two refunds submitted at the same time cannot over-refund. Refunds are
idempotent: retrying with the same Idempotency-Key returns the same refund.

## Refund statuses
A refund moves PENDING, then PROCESSING, then SUCCEEDED or FAILED. It is processed by a background
worker; a SUCCEEDED refund writes balanced reversal entries to the ledger. A refund that is
already SUCCEEDED or FAILED is never sent to the gateway again. The intent becomes
PARTIALLY_REFUNDED or REFUNDED as refunds succeed.

## Refunds requested by AI agents
An AI agent (through the MCP server) can only request a refund. The request waits as PENDING in
Agent approvals until a merchant user approves or rejects it; no money moves before approval.
Approval re-checks the refundable amount, so a request that no longer fits is refused and stays
PENDING for a human to reject.
