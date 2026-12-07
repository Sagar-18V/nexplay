"""
The simulated gateways' OWN record of charges (D17).

A real PSP keeps a record of every charge, keyed by the merchant's idempotency reference,
and offers two calls this module models:

  * status query   GET /charges?reference=...   -> SUCCEEDED / FAILED / not found
  * void/cancel    POST /charges/void           -> closes the reference so a request that
                                                   is still in flight can no longer charge

NexPay sends its transaction id as the reference. That is what makes crash recovery
possible: after a crash we don't know what happened, but the gateway does.

The record lives in Redis, NOT in our Postgres and NOT in process memory, because it stands
in for a separate system: it must survive our API process dying mid-charge, and it must not
roll back with our database transaction.

Every write is SET NX: the first outcome recorded for a reference wins forever. A charge
that lands after a void finds the VOIDED marker and fails instead of taking money, and a
void that lands after a charge returns the charge. That single atomic step is what lets the
recovery sweeper turn "not found" into a safe, final FAILED.
"""
import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Protocol

RECORD_TTL_S = 30 * 24 * 3600   # a real gateway keeps these for months; 30 days is plenty here


class ChargeState(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    VOIDED = "VOIDED"       # closed by a void before any charge was recorded: no money moved


@dataclass(frozen=True)
class ChargeRecord:
    state: ChargeState
    amount: int
    gateway_txn_id: str | None = None
    fee_amount: int | None = None
    latency_ms: int | None = None
    error: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "ChargeRecord":
        data = json.loads(raw)
        return cls(**{**data, "state": ChargeState(data["state"])})


class ChargeStore(Protocol):
    async def get(self, gateway: str, reference: str) -> ChargeRecord | None: ...

    async def put_if_absent(self, gateway: str, reference: str, record: ChargeRecord) -> ChargeRecord:
        """Record `record` unless the reference already has one; return whichever is stored."""
        ...


def _key(gateway: str, reference: str) -> str:
    return f"mockgw:{gateway}:charge:{reference}"


class RedisChargeStore:
    def __init__(self, redis) -> None:
        self._redis = redis

    async def get(self, gateway: str, reference: str) -> ChargeRecord | None:
        raw = await self._redis.get(_key(gateway, reference))
        return ChargeRecord.from_json(raw) if raw is not None else None

    async def put_if_absent(self, gateway: str, reference: str, record: ChargeRecord) -> ChargeRecord:
        key = _key(gateway, reference)
        if await self._redis.set(key, record.to_json(), nx=True, ex=RECORD_TTL_S):
            return record
        # Lost the race (or the reference was voided): the stored record is the truth.
        stored = await self.get(gateway, reference)
        return stored if stored is not None else record


class InMemoryChargeStore:
    """Same semantics as RedisChargeStore, for unit tests."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], ChargeRecord] = {}

    async def get(self, gateway: str, reference: str) -> ChargeRecord | None:
        return self.records.get((gateway, reference))

    async def put_if_absent(self, gateway: str, reference: str, record: ChargeRecord) -> ChargeRecord:
        return self.records.setdefault((gateway, reference), record)
