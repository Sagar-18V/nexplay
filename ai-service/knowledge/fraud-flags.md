# Fraud flags

## What a fraud flag is
A fraud flag means FraudRadar, NexPay's anomaly detector, scored one of your transactions as unusual after it settled. It looks at patterns such as an amount far above your usual amounts, or a payment that needed several gateway attempts. A flag is advice for a human reviewer. It is not a decline and not a refund.

## Does a flag block or reverse my payment
No. Flags arrive after the charge has already settled, and nothing in the payment path reads them. A flagged payment that succeeded stays captured, and its ledger entries do not change. Payment decisions at charge time come only from the gateways and NexPay's rules, never from the anomaly model.

## How flags are reviewed
Every flag starts as OPEN in the review queue on the Fraud Review page. An admin confirms it (CONFIRMED, it looks fraudulent) or dismisses it (DISMISSED, a false positive), optionally with a note. Each flag can be reviewed once. Merchants can see the flags on their own transactions and their review status.

## What to do about a confirmed flag
Confirming a flag does not move money. If the payment should be returned, issue a refund for that transaction from the payment's page or the refunds API, like any other refund. If the customer is legitimate, a dismissed flag needs no action.

## Reading a flag
The score runs from 0 to 1; higher means more unusual for your account. The reasons list says what stood out, for example "amount 8.2x this merchant's median" or "needed gateway attempt 3". The source names the detector and model version that produced the flag.
