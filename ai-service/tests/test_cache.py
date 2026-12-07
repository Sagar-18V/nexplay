import asyncio
import os

import pytest

from app.cache import Cache, MemoryBackend, build_cache, cache_key


def test_key_ignores_dict_order():
    assert cache_key({"a": 1, "b": 2}, "x") == cache_key({"b": 2, "a": 1}, "x")
    assert cache_key({"a": 1}) != cache_key({"a": 2})


def test_ttl_expiry_and_counters(monkeypatch):
    import app.cache as mod
    now = [1000.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: now[0])
    c = Cache(MemoryBackend(), "t:")

    async def go():
        await c.set_json("llm", "k", {"v": 1}, ttl_s=10)
        first = await c.get_json("llm", "k")
        now[0] += 11
        second = await c.get_json("llm", "k")
        return first, second
    assert asyncio.run(go()) == ({"v": 1}, None)
    assert c.snapshot()["counters"] == {"llm.hit": 1, "llm.miss": 1}


def test_zero_ttl_is_not_stored():
    c = Cache(MemoryBackend(), "t:")
    asyncio.run(c.set_json("policy", "k", 1, ttl_s=0))
    assert asyncio.run(c.get_json("policy", "k")) is None


def test_a_broken_backend_is_a_miss_never_an_error():
    class Broken(MemoryBackend):
        async def get(self, key):
            raise ConnectionError("redis down")

        async def set(self, key, value, ttl_s):
            raise ConnectionError("redis down")
    c = Cache(Broken(), "t:")
    asyncio.run(c.set_json("stats", "k", 1, 30))
    assert asyncio.run(c.get_json("stats", "k")) is None
    assert c.snapshot()["counters"] == {"stats.error": 2}


@pytest.mark.skipif(not os.getenv("AI_TEST_REDIS_URL"), reason="AI_TEST_REDIS_URL not set")
def test_redis_backend_round_trip_and_ttl():
    import uuid

    async def go():
        c = build_cache(os.environ["AI_TEST_REDIS_URL"], f"test-{uuid.uuid4().hex[:6]}:")
        await c.set_json("llm", "k", {"v": [1, 2]}, ttl_s=30)
        got = await c.get_json("llm", "k")
        ttl = await c.backend._r.ttl(f"{c.prefix}llm:k")
        await c.delete("llm", "k")
        gone = await c.get_json("llm", "k")
        await c.close()
        return got, ttl, gone
    got, ttl, gone = asyncio.run(go())
    assert got == {"v": [1, 2]} and 0 < ttl <= 30 and gone is None
