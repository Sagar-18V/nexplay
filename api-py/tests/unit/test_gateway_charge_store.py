"""
D17: the simulated gateways' own charge record, which crash recovery relies on.

These pin the PSP-like guarantees the sweeper's safety argument depends on:
  * the outcome is recorded under our reference before the caller sees it
  * re-sending a reference never charges twice
  * void and charge are first-writer-wins, so "not found" can be made final
"""
import asyncio
import os
import random

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:1/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:1")

import pytest

from app.services.gateway_store import ChargeRecord, ChargeState, InMemoryChargeStore
from app.services.gateways import process_payment, query_charge, result_from_record, void_charge


async def _no_sleep(_):
    return None


def _charge(store, reference, seed=0, gateway="RAZORX", amount=10_000):
    return asyncio.run(process_payment(gateway, amount, "CARD", rng=random.Random(seed), sleep=_no_sleep,
                                       reference=reference, store=store))


def _first_seed(gateway, method, want_success):
    for seed in range(1000):
        r = asyncio.run(process_payment(gateway, 10_000, method, rng=random.Random(seed), sleep=_no_sleep))
        if r.success == want_success:
            return seed
    raise AssertionError("no seed")


def test_outcome_is_recorded_under_the_reference():
    store = InMemoryChargeStore()
    r = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", True))
    rec = asyncio.run(query_charge("RAZORX", "txn_1", store))
    assert r.success and rec.state == ChargeState.SUCCEEDED
    assert (rec.gateway_txn_id, rec.fee_amount, rec.amount) == (r.gateway_txn_id, r.fee_amount, 10_000)


def test_declines_are_recorded_too():
    store = InMemoryChargeStore()
    r = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", False))
    rec = asyncio.run(query_charge("RAZORX", "txn_1", store))
    assert not r.success and rec.state == ChargeState.FAILED and rec.error == r.error


def test_resending_a_reference_replays_instead_of_charging_again():
    store = InMemoryChargeStore()
    first = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", True))
    # A different seed would decline: the replay must ignore it and return the original capture.
    again = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", False))
    assert again.success and again.gateway_txn_id == first.gateway_txn_id
    assert len(store.records) == 1


def test_references_are_per_gateway():
    store = InMemoryChargeStore()
    _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", True))
    assert asyncio.run(query_charge("SWIFTPAY", "txn_1", store)) is None


def test_unknown_reference_is_not_found():
    assert asyncio.run(query_charge("RAZORX", "nope", InMemoryChargeStore())) is None


def test_void_first_blocks_a_late_charge():
    store = InMemoryChargeStore()
    voided = asyncio.run(void_charge("RAZORX", "txn_1", 10_000, store))
    late = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", True))
    assert voided.state == ChargeState.VOIDED
    assert (late.success, late.error) == (False, "charge_voided")
    assert asyncio.run(query_charge("RAZORX", "txn_1", store)).state == ChargeState.VOIDED


def test_charge_first_wins_over_a_late_void():
    store = InMemoryChargeStore()
    r = _charge(store, "txn_1", seed=_first_seed("RAZORX", "CARD", True))
    after = asyncio.run(void_charge("RAZORX", "txn_1", 10_000, store))
    assert after.state == ChargeState.SUCCEEDED and after.gateway_txn_id == r.gateway_txn_id


def test_charge_racing_a_void_mid_flight_loses():
    """The void lands while the charge's network call is in flight: no money may move."""
    store = InMemoryChargeStore()
    seed = _first_seed("RAZORX", "CARD", True)

    async def scenario():
        async def sleep_then_void(_):
            await void_charge("RAZORX", "txn_1", 10_000, store)
        return await process_payment("RAZORX", 10_000, "CARD", rng=random.Random(seed),
                                     sleep=sleep_then_void, reference="txn_1", store=store)

    r = asyncio.run(scenario())
    assert (r.success, r.error) == (False, "charge_voided")


def test_record_round_trips_through_json():
    rec = ChargeRecord(ChargeState.SUCCEEDED, 500, gateway_txn_id="rzx_1", fee_amount=10, latency_ms=300)
    assert ChargeRecord.from_json(rec.to_json()) == rec


@pytest.mark.parametrize("state,success,error", [
    (ChargeState.SUCCEEDED, True, None), (ChargeState.FAILED, False, "card_declined"),
    (ChargeState.VOIDED, False, "charge_voided"),
])
def test_result_from_record(state, success, error):
    r = result_from_record(ChargeRecord(state, 500, error="card_declined" if state == ChargeState.FAILED else None))
    assert (r.success, r.error) == (success, error)


def test_unknown_gateway_raises_on_query_and_void():
    with pytest.raises(ValueError):
        asyncio.run(query_charge("NOPE", "x", InMemoryChargeStore()))
    with pytest.raises(ValueError):
        asyncio.run(void_charge("NOPE", "x", 1, InMemoryChargeStore()))
