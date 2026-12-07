"""
Port of modules/gateways/*.adapter.js: the four simulated gateways.

Success rates, latency ranges, method affinity, amount penalties, fee formulas and
error codes are copied exactly so routing/fallback statistics stay comparable across
the cutover. The "network call" is asyncio.sleep, so the event loop keeps serving
other requests while a payment is in flight (Express gets the same from setTimeout).
"""
import asyncio
import math
import random
import time
from dataclasses import dataclass

from app.services.gateway_store import ChargeRecord, ChargeState, ChargeStore

_rng = random.Random()


def _rand(rng: random.Random, lo: int, hi: int) -> int:
    """JS: Math.floor(Math.random() * (max - min) + min) -> integer in [lo, hi)."""
    return math.floor(rng.random() * (hi - lo) + lo)


def _js_round(x: float) -> int:
    """Math.round: halves round UP (toward +inf). Python's round() is banker's rounding."""
    return math.floor(x + 0.5)


@dataclass
class GatewayResult:
    success: bool
    latency_ms: int
    gateway_txn_id: str | None = None
    fee_amount: int | None = None
    error: str | None = None
    retryable: bool | None = None


def _ok(prefix: str, latency: int, fee: int, rng) -> GatewayResult:
    return GatewayResult(True, latency, gateway_txn_id=f"{prefix}_{int(time.time() * 1000)}_{_rand(rng, 1000, 9999)}",
                         fee_amount=fee)


async def _razorx(amount: int, method: str, rng, sleep) -> GatewayResult:
    latency = _rand(rng, 200, 800)
    await sleep(latency / 1000)
    effective = 0.97 if method == "CARD" else 0.95 - 0.05
    if rng.random() > effective:
        return GatewayResult(False, latency, error=["insufficient_funds", "bank_timeout", "card_declined"][_rand(rng, 0, 3)],
                             retryable=rng.random() < 0.5)
    return _ok("rzx", latency, _js_round(amount * (2.0 / 100)), rng)


async def _stripein(amount: int, method: str, rng, sleep) -> GatewayResult:
    latency = _rand(rng, 400, 1200)
    await sleep(latency / 1000)
    if method != "CARD":
        return GatewayResult(False, latency, error="unsupported_method", retryable=False)
    if rng.random() > 0.93:
        return GatewayResult(False, latency, error="issuer_declined", retryable=rng.random() < 0.4)
    return _ok("str", latency, _js_round(amount * 0.029) + 300, rng)


async def _payflow(amount: int, method: str, rng, sleep) -> GatewayResult:
    latency = _rand(rng, 150, 500)
    await sleep(latency / 1000)
    affinity = {"UPI": 0.96, "NET_BANKING": 0.94, "CARD": 0.85, "WALLET": 0.82}
    if rng.random() > affinity.get(method, 0.85):
        return GatewayResult(False, latency, error=["upi_timeout", "bank_unavailable"][_rand(rng, 0, 2)],
                             retryable=rng.random() < 0.6)
    return _ok("pfl", latency, 0 if method == "UPI" else _js_round(amount * 0.012), rng)


async def _swiftpay(amount: int, method: str, rng, sleep) -> GatewayResult:
    latency = _rand(rng, 100, 400)
    await sleep(latency / 1000)
    rate = 0.95 if method == "WALLET" else 0.88
    if amount > 5_000_000:
        rate -= 0.25
    elif amount > 1_000_000:
        rate -= 0.10
    if rng.random() > rate:
        return GatewayResult(False, latency,
                             error=["wallet_limit_exceeded", "gateway_overloaded", "timeout"][_rand(rng, 0, 3)],
                             retryable=rng.random() < 0.7)
    return _ok("swp", latency, _js_round(amount * 0.008), rng)


ADAPTERS = {"RAZORX": _razorx, "STRIPEIN": _stripein, "PAYFLOW": _payflow, "SWIFTPAY": _swiftpay}


async def process_payment(gateway: str, amount: int, method: str,
                          rng: random.Random | None = None, sleep=asyncio.sleep, *,
                          reference: str | None = None, store: ChargeStore | None = None) -> GatewayResult:
    """
    Charge through a simulated gateway.

    With `reference` + `store` (the payment path always passes both) the gateway behaves
    like a real PSP with idempotency keys (D17): it records the outcome under the reference
    BEFORE replying, so if we crash while the reply is in flight the outcome can still be
    looked up with query_charge(). Re-sending a reference never charges twice: it returns
    the recorded outcome. A reference that recovery voided refuses to charge.
    """
    adapter = ADAPTERS.get(gateway)
    if adapter is None:
        raise ValueError(f"Unknown gateway: {gateway}")
    if reference is None or store is None:
        return await adapter(amount, method, rng or _rng, sleep)

    if (existing := await store.get(gateway, reference)) is not None:
        return result_from_record(existing)
    result = await adapter(amount, method, rng or _rng, sleep)
    stored = await store.put_if_absent(gateway, reference, _record_from_result(result, amount))
    return result_from_record(stored)


def _record_from_result(result: GatewayResult, amount: int) -> ChargeRecord:
    return ChargeRecord(
        state=ChargeState.SUCCEEDED if result.success else ChargeState.FAILED, amount=amount,
        gateway_txn_id=result.gateway_txn_id, fee_amount=result.fee_amount,
        latency_ms=result.latency_ms, error=result.error,
    )


def result_from_record(record: ChargeRecord) -> GatewayResult:
    if record.state == ChargeState.SUCCEEDED:
        return GatewayResult(True, record.latency_ms or 0, gateway_txn_id=record.gateway_txn_id,
                             fee_amount=record.fee_amount)
    if record.state == ChargeState.VOIDED:
        return GatewayResult(False, 0, error="charge_voided", retryable=False)
    return GatewayResult(False, record.latency_ms or 0, error=record.error, retryable=False)


# ---------------------------------------------------------------- status query + void (D17)
async def query_charge(gateway: str, reference: str, store: ChargeStore) -> ChargeRecord | None:
    """What does the gateway say happened to this reference? None = it never saw a charge."""
    if gateway not in ADAPTERS:
        raise ValueError(f"Unknown gateway: {gateway}")
    return await store.get(gateway, reference)


async def void_charge(gateway: str, reference: str, amount: int, store: ChargeStore) -> ChargeRecord:
    """
    Close a reference that has no outcome yet, so no in-flight request can charge it later.
    Returns the record that now stands: VOIDED if we closed it first, otherwise the charge
    outcome that beat us (which the caller must then honour, money may have moved).
    """
    if gateway not in ADAPTERS:
        raise ValueError(f"Unknown gateway: {gateway}")
    return await store.put_if_absent(gateway, reference, ChargeRecord(state=ChargeState.VOIDED, amount=amount))


# ---------------------------------------------------------------- refunds (Step 6)
@dataclass
class RefundResult:
    success: bool
    gateway_refund_ref: str | None = None
    error: str | None = None
    retryable: bool | None = None


# (latency range ms, failure threshold, error code, ref prefix) — from each adapter's processRefund.
# Every refund failure in the Node adapters is retryable.
_REFUND_PROFILES = {
    "RAZORX": ((300, 1000), 0.97, "gateway_timeout", "rzx_rf"),
    "STRIPEIN": ((500, 1500), 0.95, "processing_error", "str_rf"),
    "PAYFLOW": ((200, 800), 0.96, "npci_delay", "pfl_rf"),
    "SWIFTPAY": ((300, 2000), 0.90, "refund_queue_full", "swp_rf"),   # "the flaky refunder"
}


def process_refund(gateway: str, amount: int, rng: random.Random | None = None,
                   sleep=time.sleep) -> RefundResult:
    """Synchronous: runs inside a Celery worker (Celery tasks are sync)."""
    if gateway not in _REFUND_PROFILES:
        raise ValueError(f"Unknown gateway: {gateway}")
    rng = rng or _rng
    (lo, hi), threshold, error, prefix = _REFUND_PROFILES[gateway]
    sleep(_rand(rng, lo, hi) / 1000)
    if rng.random() > threshold:
        return RefundResult(False, error=error, retryable=True)
    return RefundResult(True, gateway_refund_ref=f"{prefix}_{int(time.time() * 1000)}_{_rand(rng, 1000, 9999)}")
