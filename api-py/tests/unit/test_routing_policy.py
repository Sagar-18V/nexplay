"""
Routing policy (Alembic 0004): weights as data. Pure-function checks here; the propose ->
approve -> route lifecycle against a live stack is in tests/contract/test_routing_contract.py.
"""
import copy
import importlib.util
import random
from collections import Counter
from pathlib import Path

import pytest

from app.core.errors import AppError
from app.services.routing import (
    DEFAULT_WEIGHTS, parse_rationale, parse_weights, parse_window, route_payment, weights_from_json,
    weights_to_json,
)


def _doc() -> dict:
    return copy.deepcopy(weights_to_json(DEFAULT_WEIGHTS))


def test_defaults_round_trip_and_are_valid():
    assert parse_weights(_doc()) == DEFAULT_WEIGHTS
    assert weights_from_json(weights_to_json(DEFAULT_WEIGHTS)) == DEFAULT_WEIGHTS


def test_migration_seed_equals_code_defaults():
    """Version 1 in the database must route exactly like the old constants did."""
    path = Path(__file__).parents[2] / "migrations/versions/0004_routing_policies.py"
    spec = importlib.util.spec_from_file_location("m0004", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seeded = {m: [tuple(p) for p in rows] for m, rows in mod.V1_WEIGHTS.items()}
    assert seeded == DEFAULT_WEIGHTS


def test_order_is_preserved():
    """JSONB sorts object keys; a list per method keeps the tie-break order."""
    assert [g for g, _ in parse_weights(_doc())["UPI"]] == ["RAZORX", "PAYFLOW", "STRIPEIN", "SWIFTPAY"]


@pytest.mark.parametrize("mutate, message", [
    (lambda d: d.pop("WALLET"), "exactly these methods"),
    (lambda d: d.update(CRYPTO=[]), "exactly these methods"),
    (lambda d: d.update(CARD={"RAZORX": 100}), "must be a list"),
    (lambda d: d["CARD"][0].update(gateway="NOPE"), "unknown gateway"),
    (lambda d: d["CARD"][0].update(weight=40.0), "integer"),
    (lambda d: d["CARD"][0].update(weight=True), "integer"),
    (lambda d: d["CARD"][0].update(weight=-1), "integer"),
    (lambda d: d["CARD"].pop(), "each gateway exactly once"),
    (lambda d: d["CARD"].append({"gateway": "RAZORX", "weight": 0}), "each gateway exactly once"),
    (lambda d: d["CARD"][0].update(weight=41), "sum to 100"),
    (lambda d: d["CARD"][0].update(extra=1), "{gateway, weight}"),
])
def test_invalid_weights_are_400(mutate, message):
    doc = _doc()
    mutate(doc)
    with pytest.raises(AppError) as exc:
        parse_weights(doc)
    assert exc.value.status == 400 and message in exc.value.message


def test_weights_must_be_an_object():
    with pytest.raises(AppError):
        parse_weights([1, 2])


def test_routing_uses_supplied_weights():
    doc = _doc()
    doc["CARD"] = [{"gateway": "PAYFLOW", "weight": 70}, {"gateway": "RAZORX", "weight": 30},
                   {"gateway": "STRIPEIN", "weight": 0}, {"gateway": "SWIFTPAY", "weight": 0}]
    weights = parse_weights(doc)
    rng = random.Random(11)
    picks = Counter(route_payment("CARD", 1000, rng=rng, weights=weights) for _ in range(20000))
    assert set(picks) == {"PAYFLOW", "RAZORX"}           # zero weight: never the first pick
    assert abs(picks["PAYFLOW"] / 20000 - 0.70) < 0.02


def test_zero_weight_never_wins_a_zero_roll():
    weights = parse_weights(_doc() | {"CARD": [
        {"gateway": "SWIFTPAY", "weight": 0}, {"gateway": "RAZORX", "weight": 100},
        {"gateway": "STRIPEIN", "weight": 0}, {"gateway": "PAYFLOW", "weight": 0}]})

    class Zero(random.Random):
        def random(self):
            return 0.0
    assert route_payment("CARD", 1000, rng=Zero(), weights=weights) == "RAZORX"


def test_all_remaining_zero_returns_none_so_fallback_order_applies():
    weights = parse_weights(_doc() | {"CARD": [
        {"gateway": "RAZORX", "weight": 100}, {"gateway": "STRIPEIN", "weight": 0},
        {"gateway": "PAYFLOW", "weight": 0}, {"gateway": "SWIFTPAY", "weight": 0}]})
    assert route_payment("CARD", 1000, exclude=["RAZORX"], weights=weights) is None


def test_rationale_and_window():
    assert parse_rationale("  more UPI to PayFlow  ", required=True) == "more UPI to PayFlow"
    for bad in (None, "", "   ", 5, "x" * 2001):
        with pytest.raises(AppError):
            parse_rationale(bad, required=True)
    assert parse_window(None) == 60 and parse_window("15") == 15
    for bad in ("0", "abc", "100000", "-5"):
        with pytest.raises(AppError):
            parse_window(bad)
