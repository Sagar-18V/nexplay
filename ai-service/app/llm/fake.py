"""
Deterministic stand-ins for a model, used by CI, tests and `docker compose` without a model.

FakeLLM answers from the structured `context` with a plain-Python responder registered per
schema (for routing: a simple "shift weight toward the healthier gateway" heuristic), so the
whole agent graph, guardrails, caching and the real NexPay API all run, only the model is fake.
ScriptedLLM returns canned answers in order, for tests that need a specific (even bad) answer.
"""
from collections.abc import Callable
from typing import Any

from app.llm.base import LLMError, LLMResult

Responder = Callable[[dict], dict[str, Any]]


class FakeLLM:
    provider = "fake"

    def __init__(self, model: str, responders: dict[str, Responder]):
        self.model = model
        self.responders = responders
        self.calls: list[dict] = []

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        self.calls.append({"schema_name": schema_name, "system": system, "user": user})
        responder = self.responders.get(schema_name)
        if responder is None or context is None:
            raise LLMError(f"fake LLM has no responder for {schema_name!r}")
        return LLMResult(data=responder(context), provider=self.provider, model=self.model)

    async def aclose(self) -> None:
        pass


class ScriptedLLM:
    provider = "scripted"

    def __init__(self, answers: list[dict[str, Any] | Exception], model: str = "scripted"):
        self.model = model
        self.answers = list(answers)
        self.calls: list[dict] = []

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        self.calls.append({"schema_name": schema_name, "system": system, "user": user, "context": context})
        if not self.answers:
            raise LLMError("scripted LLM ran out of answers")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return LLMResult(data=answer, provider=self.provider, model=self.model)

    async def aclose(self) -> None:
        pass
