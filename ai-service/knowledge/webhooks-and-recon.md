# Webhooks and reconciliation

## Webhook events
NexPay sends `payment.success`, `payment.failed` and `refund.approval_requested` to the merchant's
webhook URL. Each request is signed: `X-NexPay-Signature` is the hex HMAC-SHA256 of the exact
request body with the merchant's API key, and `X-NexPay-Event` names the event. Verify the
signature over the raw body before parsing it.

## Webhook retries and failures
A delivery that times out (5 seconds) or returns a non-2xx status is retried twice, after 2 and
then 4 seconds. After the third failure the webhook is marked FAILED and listed under failed
webhooks. URLs that resolve to private or internal addresses are refused at registration and at
delivery time (SSRF protection), and are not retried.

## Daily reconciliation
Every day at 02:00 UTC NexPay compares its successful transactions with each gateway's settlement
file. Discrepancies are classified as MISSING_AT_GATEWAY (we recorded a success the gateway does
not have), MISSING_IN_DB (the gateway settled something we have no record of), AMOUNT_MISMATCH or
STATUS_MISMATCH. Each discrepancy starts OPEN and is moved to INVESTIGATING, RESOLVED or IGNORED
with a note.
