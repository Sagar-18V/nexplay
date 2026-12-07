"""
Embedding models behind one interface, with a per-text cache.

  ollama   POST /api/embed      (default model nomic-embed-text; local, free)
  openai   POST /embeddings     (OpenAI or compatible; default text-embedding-3-small)
  hash     hashed bag of words  (no model: CI, tests, and the fallback for Claude, which
                                 has no embeddings endpoint). Lexical, not semantic, but
                                 deterministic and good enough for a small runbook corpus.

CachedEmbedder caches each text's vector under (provider, model, sha256(text)), so restarting
the service, or re-indexing an unchanged corpus, costs no embedding calls at all.
"""
import hashlib
import math
import re
from typing import Protocol

import httpx

from app.cache import Cache, cache_key
from app.llm.base import LLMError

TOKEN = re.compile(r"[a-z0-9_]+")
STOPWORDS = frozenset("""a an and are as at be by can do does for from has have how i if in is it its my
of on or our so that the their them then there this to was we what when where which who why will with you
your not no""".split())


def _terms(text: str) -> list[str]:
    """Words minus stopwords; `upi_timeout` also counts as `upi` and `timeout`."""
    out = []
    for tok in TOKEN.findall(text.lower()):
        if tok in STOPWORDS:
            continue
        out.append(tok)
        if "_" in tok:
            out += [p for p in tok.split("_") if p and p not in STOPWORDS]
    return out


class Embedder(Protocol):
    provider: str
    model: str
    async def embed(self, texts: list[str]) -> list[list[float]]: ...
    async def aclose(self) -> None: ...


def _normalise(v: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


class HashEmbedder:
    provider, model = "hash", "hash-512-v2"
    DIM = 512

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            v = [0.0] * self.DIM
            counts: dict[str, int] = {}
            for term in _terms(text):
                counts[term] = counts.get(term, 0) + 1
            for term, n in counts.items():   # sublinear tf: a repeated word doesn't dominate
                h = int.from_bytes(hashlib.blake2b(term.encode(), digest_size=4).digest(), "big")
                v[h % self.DIM] += 1.0 + math.log(n)
            out.append(_normalise(v))
        return out

    async def aclose(self) -> None:
        pass


class OllamaEmbedder:
    provider = "ollama"

    def __init__(self, base_url: str, model: str, *, timeout_s: float, transport=None):
        self.model = model
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            r = await self._http.post("/api/embed", json={"model": self.model, "input": texts})
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama unreachable for embeddings ({type(exc).__name__}). Is `{self.model}` pulled?") from exc
        if r.status_code != 200:
            raise LLMError(f"Ollama embed {r.status_code}: {r.text[:300]}")
        vectors = r.json().get("embeddings") or []
        if len(vectors) != len(texts):
            raise LLMError("Ollama returned the wrong number of embeddings")
        return [_normalise(v) for v in vectors]

    async def aclose(self) -> None:
        await self._http.aclose()


class OpenAIEmbedder:
    provider = "openai"

    def __init__(self, base_url: str, api_key: str | None, model: str, *, timeout_s: float, transport=None):
        self.model = model
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, headers=headers,
                                       transport=transport)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            r = await self._http.post("/embeddings", json={"model": self.model, "input": texts})
        except httpx.HTTPError as exc:
            raise LLMError(f"embeddings server unreachable ({type(exc).__name__})") from exc
        if r.status_code != 200:
            raise LLMError(f"embeddings {r.status_code}: {r.text[:300]}")
        rows = sorted(r.json().get("data") or [], key=lambda d: d["index"])
        if len(rows) != len(texts):
            raise LLMError("embeddings server returned the wrong number of vectors")
        return [_normalise(d["embedding"]) for d in rows]

    async def aclose(self) -> None:
        await self._http.aclose()


class CachedEmbedder:
    def __init__(self, inner: Embedder, cache: Cache, ttl_s: int):
        self.inner, self.cache, self.ttl_s = inner, cache, ttl_s
        self.provider, self.model = inner.provider, inner.model

    async def embed(self, texts: list[str]) -> list[list[float]]:
        keys = [cache_key(self.provider, self.model, hashlib.sha256(t.encode()).hexdigest()) for t in texts]
        out: list[list[float] | None] = [await self.cache.get_json("embed", k) for k in keys]
        missing = [i for i, v in enumerate(out) if v is None]
        if missing:
            fresh = await self.inner.embed([texts[i] for i in missing])
            for i, v in zip(missing, fresh):
                out[i] = v
                await self.cache.set_json("embed", keys[i], v, self.ttl_s)
        return out  # type: ignore[return-value]

    async def aclose(self) -> None:
        await self.inner.aclose()
