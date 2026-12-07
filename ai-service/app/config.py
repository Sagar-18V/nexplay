"""
Settings for the AI service, all from the environment (or ai-service/.env).

The LLM is pluggable: LLM_PROVIDER picks the adapter, LLM_MODEL the model.
  ollama     local and free, the default  (OLLAMA_URL, LLM_MODEL default llama3.1:8b)
  openai     OpenAI or any OpenAI-compatible server: Groq, vLLM, LM Studio, Together ...
             (OPENAI_BASE_URL, OPENAI_API_KEY, LLM_MODEL required)
  anthropic  Claude (ANTHROPIC_API_KEY, LLM_MODEL default claude-opus-5-5)
  fake       deterministic, no network: CI and tests
"""
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_MODELS = {"ollama": "llama3.1:8b", "anthropic": "claude-opus-5-5", "fake": "fake-routing-heuristic"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ---- LLM
    llm_provider: Literal["ollama", "openai", "anthropic", "fake"] = "ollama"
    llm_model: str | None = None
    llm_timeout_s: float = 180.0
    llm_temperature: float = 0.0           # proposals should be reproducible (ignored by anthropic)
    ollama_url: str = "http://localhost:11434"
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str | None = None
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"

    # ---- cache (Redis if REDIS_URL is set, else in-process)
    redis_url: str | None = None
    cache_prefix: str = "ai:"
    llm_cache_ttl_s: int = 3600            # same prompt + model + schema -> same answer, no new call
    policy_cache_ttl_s: int = 10
    stats_cache_ttl_s: int = 30
    auth_cache_ttl_s: int = 60

    # ---- NexPay
    nexpay_api_url: str = "http://localhost:8080"
    nexpay_agent_key: str | None = None    # needs routing:read + routing:propose (ADMIN-minted)

    # ---- routing-policy agent guardrails
    routing_max_step: int = 10             # max change per gateway x method cell, in weight points
    routing_min_samples: int = 30          # a method needs this many settled attempts to change
    routing_healthy_success_rate: float = 0.90   # a gateway this healthy can't be set to 0
    routing_max_llm_attempts: int = 3      # first try + retries with guardrail feedback
    routing_agent_interval_s: int = 0      # >0: run on a timer (proposals only; humans approve)
    routing_window_minutes: int = 60

    @property
    def model(self) -> str:
        if self.llm_model:
            return self.llm_model
        if self.llm_provider == "openai":
            raise ValueError("LLM_MODEL is required when LLM_PROVIDER=openai")
        return DEFAULT_MODELS[self.llm_provider]


@lru_cache
def get_settings() -> Settings:
    return Settings()
