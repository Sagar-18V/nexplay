"""
One small cache for everything the AI service repeats:

  llm:*     LLM responses, keyed by a hash of (provider, model, prompts, schema). A re-run on
            unchanged data costs nothing and returns the same proposal.
  policy:*  the active routing policy        (short TTL: humans change it)
  stats:*   gateway stats per window          (short TTL: traffic changes it)
  auth:*    a dashboard token -> its merchant (so every request isn't a call to /v1/auth/me)
  embed:*   embeddings (Phase 3 copilot)

Redis when REDIS_URL is set (shared by every ai-service replica, survives restarts), else
an in-process TTL dict. A cache is an optimisation, so a Redis failure is logged and
treated as a miss: it never fails a request.
"""
import hashlib
import json
import logging
import time
from collections import Counter
from typing import Any, Protocol

log = logging.getLogger("ai.cache")


def cache_key(*parts: Any) -> str:
    """Stable hash of JSON-able parts (dict keys sorted, so order never splits the cache)."""
    raw = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


class Backend(Protocol):
    name: str
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl_s: int) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def incr(self, key: str, ttl_s: int) -> int: ...
    async def close(self) -> None: ...


class MemoryBackend:
    name = "memory"

    def __init__(self, max_items: int = 5000):
        self._data: dict[str, tuple[float, str]] = {}
        self._max = max_items

    async def get(self, key: str) -> str | None:
        hit = self._data.get(key)
        if hit is None:
            return None
        if hit[0] < time.monotonic():
            self._data.pop(key, None)
            return None
        return hit[1]

    async def set(self, key: str, value: str, ttl_s: int) -> None:
        if len(self._data) >= self._max:                  # crude bound: drop the oldest insert
            self._data.pop(next(iter(self._data)))
        self._data[key] = (time.monotonic() + ttl_s, value)

    async def delete(self, key: str) -> None:
        self._data.pop(key, None)

    async def incr(self, key: str, ttl_s: int) -> int:
        """Fixed-window counter: the window starts at the first hit and lasts ttl_s."""
        current = await self.get(key)
        if current is None:
            self._data[key] = (time.monotonic() + ttl_s, "1")
            return 1
        expires = self._data[key][0]
        self._data[key] = (expires, str(int(current) + 1))
        return int(current) + 1

    async def close(self) -> None:
        self._data.clear()


class RedisBackend:
    name = "redis"

    def __init__(self, url: str):
        import redis.asyncio as redis
        self._r = redis.Redis.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)

    async def get(self, key: str) -> str | None:
        return await self._r.get(key)

    async def set(self, key: str, value: str, ttl_s: int) -> None:
        await self._r.set(key, value, ex=ttl_s)

    async def delete(self, key: str) -> None:
        await self._r.delete(key)

    async def incr(self, key: str, ttl_s: int) -> int:
        async with self._r.pipeline(transaction=True) as p:
            p.incr(key)
            p.expire(key, ttl_s, nx=True)
            count, _ = await p.execute()
        return int(count)

    async def close(self) -> None:
        await self._r.aclose()


class Cache:
    def __init__(self, backend: Backend, prefix: str = "ai:"):
        self.backend = backend
        self.prefix = prefix
        self.stats: Counter[str] = Counter()

    async def get_json(self, ns: str, key: str) -> Any | None:
        try:
            raw = await self.backend.get(f"{self.prefix}{ns}:{key}")
        except Exception as exc:  # noqa: BLE001 - any backend failure is a miss
            log.warning("cache get failed (%s): %s", ns, exc)
            self.stats[f"{ns}.error"] += 1
            return None
        self.stats[f"{ns}.{'hit' if raw is not None else 'miss'}"] += 1
        return json.loads(raw) if raw is not None else None

    async def set_json(self, ns: str, key: str, value: Any, ttl_s: int) -> None:
        if ttl_s <= 0:
            return
        try:
            await self.backend.set(f"{self.prefix}{ns}:{key}", json.dumps(value), ttl_s)
        except Exception as exc:  # noqa: BLE001
            log.warning("cache set failed (%s): %s", ns, exc)
            self.stats[f"{ns}.error"] += 1

    async def delete(self, ns: str, key: str) -> None:
        try:
            await self.backend.delete(f"{self.prefix}{ns}:{key}")
        except Exception as exc:  # noqa: BLE001
            log.warning("cache delete failed (%s): %s", ns, exc)

    async def hit_limit(self, ns: str, key: str, *, limit: int, window_s: int) -> bool:
        """True when this call is over `limit` in the window. Fails OPEN if the backend is down:
        a rate limit on an assistant is a cost control, not a security boundary."""
        try:
            return await self.backend.incr(f"{self.prefix}{ns}:{key}", window_s) > limit
        except Exception as exc:  # noqa: BLE001
            log.warning("rate-limit counter failed (%s): %s", ns, exc)
            return False

    def snapshot(self) -> dict:
        return {"backend": self.backend.name, "counters": dict(sorted(self.stats.items()))}

    async def close(self) -> None:
        await self.backend.close()


def build_cache(redis_url: str | None, prefix: str) -> Cache:
    return Cache(RedisBackend(redis_url) if redis_url else MemoryBackend(), prefix)
