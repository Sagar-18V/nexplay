"""Knowledge base: chunking, retrieval quality on the real runbooks, embedding cache, adapters."""
import asyncio
import json

import httpx
import pytest

from app.cache import Cache, MemoryBackend
from app.llm.base import LLMError
from app.rag.embed import CachedEmbedder, HashEmbedder, OllamaEmbedder, OpenAIEmbedder
from app.rag.index import VectorIndex, load_chunks


def test_runbooks_chunk_by_section_with_stable_ids():
    chunks = load_chunks()
    ids = [c.id for c in chunks]
    assert len(ids) == len(set(ids)) and len(chunks) >= 15
    assert "payment-failures#razorx-decline-codes" in ids
    assert all(c.text and " > " in c.title for c in chunks)


@pytest.mark.parametrize("question, expected", [
    ("what does upi_timeout mean", "payment-failures#payflow-decline-codes"),
    ("why was my card declined with insufficient_funds", "payment-failures#razorx-decline-codes"),
    ("how do I verify the webhook signature", "webhooks-and-recon#webhook-events"),
    ("can an AI agent refund a customer", "refunds#refunds-requested-by-ai-agents"),
    ("who approves a routing proposal", "routing#policy-versions-and-approval"),
    ("will a fraud flag block or reverse my payment", "fraud-flags#does-a-flag-block-or-reverse-my-payment"),
])
def test_retrieval_finds_the_right_section_even_with_the_hash_embedder(question, expected):
    index = VectorIndex(HashEmbedder(), load_chunks())
    hits = asyncio.run(index.search(question, k=3))
    assert expected in [h.chunk.id for h in hits], [(h.chunk.id, round(h.score, 2)) for h in hits]


class CountingEmbedder(HashEmbedder):
    def __init__(self):
        self.texts = 0

    async def embed(self, texts):
        self.texts += len(texts)
        return await super().embed(texts)


def test_embedding_cache_means_a_rebuild_costs_nothing():
    cache = Cache(MemoryBackend(), "t:")
    inner = CountingEmbedder()
    chunks = load_chunks()
    asyncio.run(VectorIndex(CachedEmbedder(inner, cache, 3600), chunks).ensure_built())
    first = inner.texts
    asyncio.run(VectorIndex(CachedEmbedder(inner, cache, 3600), chunks).ensure_built())   # "after a restart"
    assert first == len(chunks) and inner.texts == first


def test_ollama_and_openai_embed_requests():
    seen = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[3.0, 4.0] for _ in body["input"]]})
        return httpx.Response(200, json={"data": [{"index": 1, "embedding": [0.0, 2.0]},
                                                  {"index": 0, "embedding": [2.0, 0.0]}]})
    t = httpx.MockTransport(handler)
    o = asyncio.run(OllamaEmbedder("http://ollama:11434", "nomic-embed-text", timeout_s=5, transport=t).embed(["a"]))
    assert o == [[0.6, 0.8]]                                              # normalised
    assert json.loads(seen[0].content) == {"model": "nomic-embed-text", "input": ["a"]}
    v = asyncio.run(OpenAIEmbedder("https://x.test/v1", "k", "text-embedding-3-small", timeout_s=5,
                                   transport=t).embed(["a", "b"]))
    assert v == [[1.0, 0.0], [0.0, 1.0]]                                  # reordered by index
    assert seen[1].url.path == "/v1/embeddings"


def test_embedding_outage_is_an_llm_error():
    def down(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(LLMError, match="unreachable"):
        asyncio.run(OllamaEmbedder("http://ollama:11434", "m", timeout_s=5, transport=httpx.MockTransport(down)).embed(["a"]))
