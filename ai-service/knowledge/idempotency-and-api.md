# Idempotency and the payments API

## Idempotency keys
Creating a payment intent requires an `Idempotency-Key` header. The same key from the same
merchant always returns the same intent, even when requests arrive concurrently, so a client can
safely retry after a timeout. Keys are scoped per merchant: two merchants can use the same key
without seeing each other's data. Use one new key per distinct payment you intend to make.

## Payment intent statuses
CREATED (not yet charged), PROCESSING (a gateway call is in flight), SUCCESS, FAILED, and after
refunds PARTIALLY_REFUNDED or REFUNDED. Amounts are integers in paise: ₹499.00 is 49900.

## Rate limits
Each merchant can make 30 writes and 120 reads per minute, and 10 auth requests per minute.
Over the limit the API answers 429 with a Retry-After header.
