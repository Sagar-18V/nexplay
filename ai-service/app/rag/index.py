"""
The copilot's knowledge base: NexPay runbooks in ai-service/knowledge/*.md, split into one
chunk per "## " section, embedded once, searched by cosine similarity.

Deliberately in-memory and brute force: the corpus is tens of chunks, so a full scan takes
well under a millisecond, there is nothing to operate, and the embedding cache makes a
rebuild after restart free. At tens of thousands of chunks the same `search` interface
would move to pgvector in the existing Postgres.
"""
import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

from app.rag.embed import Embedder

MAX_CHUNK = 1500
KNOWLEDGE_DIR = Path(__file__).resolve().parents[2] / "knowledge"


@dataclass(frozen=True)
class Chunk:
    id: str          # "<file stem>#<section slug>"
    title: str       # "Doc title > Section"
    text: str


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def load_chunks(directory: Path = KNOWLEDGE_DIR) -> list[Chunk]:
    chunks: list[Chunk] = []
    for path in sorted(directory.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        doc_title = next((ln[2:].strip() for ln in text.splitlines() if ln.startswith("# ")), path.stem)
        for section in re.split(r"(?m)^## ", text)[1:]:
            heading, _, body = section.partition("\n")
            body = body.strip()
            if not body:
                continue
            for i in range(0, len(body), MAX_CHUNK):
                part = body[i:i + MAX_CHUNK]
                suffix = f"-{i // MAX_CHUNK + 1}" if len(body) > MAX_CHUNK else ""
                chunks.append(Chunk(id=f"{path.stem}#{_slug(heading)}{suffix}",
                                    title=f"{doc_title} > {heading.strip()}", text=part))
    return chunks


@dataclass
class Hit:
    chunk: Chunk
    score: float


class VectorIndex:
    def __init__(self, embedder: Embedder, chunks: list[Chunk]):
        self.embedder = embedder
        self.chunks = chunks
        self._vectors: list[list[float]] | None = None
        self._lock = asyncio.Lock()

    async def ensure_built(self) -> None:
        if self._vectors is not None:
            return
        async with self._lock:
            if self._vectors is None:
                # Embed "title + text" so a section is findable by its heading too.
                self._vectors = await self.embedder.embed([f"{c.title}\n{c.text}" for c in self.chunks])

    async def search(self, query: str, k: int = 4, min_score: float = 0.15) -> list[Hit]:
        await self.ensure_built()
        if not self.chunks:
            return []
        (q,) = await self.embedder.embed([query])
        scored = [Hit(c, sum(a * b for a, b in zip(q, v))) for c, v in zip(self.chunks, self._vectors)]
        scored.sort(key=lambda h: h.score, reverse=True)
        return [h for h in scored[:k] if h.score >= min_score]
