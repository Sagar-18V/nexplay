"""
Claude through the official Anthropic SDK.

  * output_config.format (json_schema) constrains the answer to the schema;
  * adaptive thinking is always on for current Claude models; `effort` sets how hard it thinks;
  * server-side fallbacks ("default") re-run a request a safety classifier declined on a
    fallback model inside the same call (Claude API only; Bedrock/Vertex/Foundry don't have it).
Credentials come from the environment (ANTHROPIC_API_KEY, or an `ant auth login` profile).
"""
from typing import Any

from app.llm.base import LLMError, LLMResult, parse_json_object

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicLLM:
    provider = "anthropic"

    def __init__(self, model: str, *, timeout_s: float, effort: str, client: Any | None = None):
        import anthropic
        self.model = model
        self.effort = effort
        self._client = client or anthropic.AsyncAnthropic(timeout=timeout_s)
        self._errors = anthropic

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        try:
            response = await self._client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
                system=system,
                messages=[{"role": "user", "content": user}],
            )
        except self._errors.APIConnectionError as exc:
            raise LLMError(f"Claude API unreachable ({type(exc).__name__})") from exc
        except self._errors.APIStatusError as exc:
            raise LLMError(f"Claude API {exc.status_code}: {exc.message}") from exc
        if response.stop_reason == "refusal":
            category = getattr(response.stop_details, "category", None) if response.stop_details else None
            raise LLMError(f"Claude declined the request (category: {category})")
        if response.stop_reason == "max_tokens":
            raise LLMError("Claude hit max_tokens before finishing the JSON")
        text = next((b.text for b in response.content if b.type == "text"), None)
        return LLMResult(data=parse_json_object(text), provider=self.provider, model=response.model,
                         usage={"input_tokens": response.usage.input_tokens,
                                "output_tokens": response.usage.output_tokens})

    async def aclose(self) -> None:
        await self._client.close()
