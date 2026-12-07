"""Pick the LLM adapter from settings and wrap it with the response cache."""
from app.cache import Cache
from app.config import Settings
from app.llm.base import LLM, CachedLLM, LLMError, LLMResult

__all__ = ["LLM", "LLMError", "LLMResult", "build_embedder", "build_llm"]


def build_llm(settings: Settings, cache: Cache) -> LLM:
    model = settings.model
    if settings.llm_provider == "ollama":
        from app.llm.ollama import OllamaLLM
        inner = OllamaLLM(settings.ollama_url, model, timeout_s=settings.llm_timeout_s,
                          temperature=settings.llm_temperature)
    elif settings.llm_provider == "openai":
        from app.llm.openai_compat import OpenAICompatLLM
        inner = OpenAICompatLLM(settings.openai_base_url, settings.openai_api_key, model,
                                timeout_s=settings.llm_timeout_s, temperature=settings.llm_temperature)
    elif settings.llm_provider == "anthropic":
        from app.llm.anthropic_llm import AnthropicLLM
        inner = AnthropicLLM(model, timeout_s=settings.llm_timeout_s, effort=settings.anthropic_effort)
    else:
        from app.agents.copilot.heuristic import heuristic_answer, heuristic_plan
        from app.agents.copilot.prompts import ANSWER_SCHEMA_NAME, PLAN_SCHEMA_NAME
        from app.agents.routing.heuristic import ROUTING_SCHEMA_NAME, heuristic_proposal
        from app.llm.fake import FakeLLM
        inner = FakeLLM(model, {
            ROUTING_SCHEMA_NAME: lambda ctx: heuristic_proposal(
                ctx, max_step=settings.routing_max_step, min_samples=settings.routing_min_samples),
            PLAN_SCHEMA_NAME: heuristic_plan,
            ANSWER_SCHEMA_NAME: heuristic_answer,
        })
    return CachedLLM(inner, cache, settings.llm_cache_ttl_s)


def build_embedder(settings: Settings, cache: Cache):
    from app.rag.embed import CachedEmbedder, HashEmbedder, OllamaEmbedder, OpenAIEmbedder
    backend, model = settings.embed_backend, settings.embedding_model
    if backend == "ollama":
        inner = OllamaEmbedder(settings.ollama_url, model, timeout_s=settings.llm_timeout_s)
    elif backend == "openai":
        inner = OpenAIEmbedder(settings.openai_base_url, settings.openai_api_key, model,
                               timeout_s=settings.llm_timeout_s)
    else:
        inner = HashEmbedder()
    return CachedEmbedder(inner, cache, settings.embed_cache_ttl_s)
