"""
The one interface every model sits behind: "given these prompts, return JSON matching this
schema". Agents never import a provider; they get an `LLM` and call `complete_json`.

Why JSON-schema output and not free text: every provider here can constrain decoding to a
schema (Ollama `format`, OpenAI `response_format`, Claude `output_config.format`), so the
agent receives data it can validate, never prose it has to scrape. The deterministic
guardrails then decide whether that data is acceptable.
"""
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.cache import Cache, cache_key


class LLMError(Exception):
    """The model could not produce a usable answer (unreachable, refused, invalid JSON)."""


@dataclass
class LLMResult:
    data: dict[str, Any]
    provider: str
    model: str
    cached: bool = False
    usage: dict[str, int] = field(default_factory=dict)


class LLM(Protocol):
    provider: str
    model: str

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        """`context` is the structured data the prompt was rendered from. Real models read the
        prompt; the fake model reads `context`, so tests exercise the same graph without a model."""
        ...

    async def aclose(self) -> None: ...


class CachedLLM:
    """Wraps any LLM with a response cache keyed by everything that can change the answer."""

    def __init__(self, inner: LLM, cache: Cache, ttl_s: int):
        self.inner, self.cache, self.ttl_s = inner, cache, ttl_s
        self.provider, self.model = inner.provider, inner.model

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        key = cache_key(self.provider, self.model, schema_name, schema, system, user,
                        context if self.provider == "fake" else None)
        if (hit := await self.cache.get_json("llm", key)) is not None:
            return LLMResult(data=hit, provider=self.provider, model=self.model, cached=True)
        result = await self.inner.complete_json(system=system, user=user, schema=schema,
                                                schema_name=schema_name, context=context)
        await self.cache.set_json("llm", key, result.data, self.ttl_s)
        return result

    async def aclose(self) -> None:
        await self.inner.aclose()


def parse_json_object(text: str) -> dict[str, Any]:
    import json
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise LLMError(f"model returned invalid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise LLMError("model returned JSON that is not an object")
    return data
