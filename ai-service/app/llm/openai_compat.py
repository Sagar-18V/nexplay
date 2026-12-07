"""
OpenAI's Chat Completions API, and everything that speaks it: OpenAI, Groq, Together,
Fireworks, vLLM, LM Studio, and Ollama's own /v1 endpoint. Point OPENAI_BASE_URL at the
server and set LLM_MODEL.

`response_format: json_schema` with `strict: true` asks the server to constrain output to the
schema. Servers that ignore it still get the schema in the system prompt, and the result is
validated by the agent's guardrails either way.
"""
import json

import httpx

from app.llm.base import LLMError, LLMResult, parse_json_object


class OpenAICompatLLM:
    provider = "openai"

    def __init__(self, base_url: str, api_key: str | None, model: str, *, timeout_s: float,
                 temperature: float, transport: httpx.AsyncBaseTransport | None = None):
        self.model = model
        self.temperature = temperature
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, headers=headers,
                                       transport=transport)

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        body = {
            "model": self.model, "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": f"{system}\n\nRespond with JSON matching this schema:\n"
                                              f"{json.dumps(schema)}"},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": schema_name, "schema": schema, "strict": True}},
        }
        try:
            r = await self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise LLMError(f"LLM server unreachable at {self._http.base_url} ({type(exc).__name__})") from exc
        if r.status_code != 200:
            raise LLMError(f"LLM server {r.status_code}: {r.text[:300]}")
        payload = r.json()
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        if message.get("refusal"):
            raise LLMError(f"model refused: {message['refusal']}")
        if choice.get("finish_reason") == "length":
            raise LLMError("model hit its output limit before finishing the JSON")
        usage = payload.get("usage") or {}
        return LLMResult(data=parse_json_object(message.get("content")), provider=self.provider, model=self.model,
                         usage={"input_tokens": usage.get("prompt_tokens", 0),
                                "output_tokens": usage.get("completion_tokens", 0)})

    async def aclose(self) -> None:
        await self._http.aclose()
