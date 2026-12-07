# Payment failures and decline codes

## How a payment is attempted
A payment intent is charged on one gateway first, chosen by the routing policy's weights for its
method. If that attempt fails, NexPay falls back to another gateway that has not been tried yet,
up to 3 gateways in total. Every attempt is its own transaction row, so an intent that succeeded on
the second gateway shows one FAILED and one SUCCESS transaction. The intent is FAILED only when
every attempt failed. A failed attempt is never charged to the customer.

## RazorX decline codes
RazorX succeeds about 97% of the time for CARD and about 90% for other methods.
- `insufficient_funds`: the customer's account did not have enough balance. Retrying the same card
  rarely helps; ask the customer for another payment method.
- `bank_timeout`: the issuing bank did not answer in time. Usually transient; the fallback to
  another gateway often succeeds.
- `card_declined`: the issuer declined without a specific reason. The customer should contact
  their bank or use another card.

## StripeIn decline codes
StripeIn supports CARD only, with about 93% success.
- `unsupported_method`: StripeIn was tried for UPI, NET_BANKING or WALLET. This is not a customer
  problem; it happens when routing or fallback reaches StripeIn for a non-card payment, and the
  next gateway is tried automatically. Many of these suggest lowering StripeIn's weight for
  non-card methods.
- `issuer_declined`: the card issuer refused the charge.

## PayFlow decline codes
PayFlow is strongest on UPI (about 96%) and NET_BANKING (about 94%), weaker on CARD (85%) and
WALLET (82%). It charges no fee on UPI.
- `upi_timeout`: the UPI app or the customer's bank did not confirm in time. Often transient.
- `bank_unavailable`: the bank's systems were down. Transient; fallback usually succeeds.

## SwiftPay decline codes
SwiftPay is the fastest gateway and strongest on WALLET (about 95%; 88% for other methods). Its
success rate drops for large payments: 10 points lower above ₹10,000 and 25 points lower above
₹50,000, which is why routing halves its weight above ₹10,000.
- `wallet_limit_exceeded`: the wallet's balance or daily limit was too low.
- `gateway_overloaded`: SwiftPay shed load. Transient.
- `timeout`: SwiftPay did not answer in time. Transient.

## Retryable versus final failures
Each failed attempt records whether the gateway marked it retryable. Timeouts, overloads and bank
outages are usually retryable; insufficient funds and issuer declines usually are not. NexPay's
automatic fallback already retries on other gateways, so a merchant should not resubmit a FAILED
intent with the same Idempotency-Key: that returns the same FAILED intent. Create a new intent
with a new key if the customer wants to try again.

## Payments stuck in PROCESSING
An intent is PROCESSING while a gateway call is in flight. If the API process crashes mid-charge,
a recovery sweeper (every 60 seconds) finds intents stuck in PROCESSING for more than 2 minutes,
asks the gateway what happened to that transaction id, and settles the intent as SUCCESS or
FAILED. The customer is never charged twice, because the transaction id is the gateway's
idempotency reference.
