"""
Ollama (https://ollama.com): open models on your own machine, no API key, no per-token cost.

POST /api/chat with `format` set to a JSON schema makes Ollama constrain generation to that
schema (structured outputs). temperature 0 keeps answers reproducible.
"""
import httpx

from app.llm.base import LLMError, LLMResult, parse_json_object


class OllamaLLM:
    provider = "ollama"

    def __init__(self, base_url: str, model: str, *, timeout_s: float, temperature: float,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.model = model
        self.temperature = temperature
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout_s, transport=transport)

    async def complete_json(self, *, system: str, user: str, schema: dict, schema_name: str,
                            context: dict | None = None) -> LLMResult:
        body = {
            "model": self.model, "stream": False, "format": schema,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "options": {"temperature": self.temperature},
        }
        try:
            r = await self._http.post("/api/chat", json=body)
        except httpx.HTTPError as exc:
            raise LLMError(f"Ollama unreachable at {self._http.base_url} ({type(exc).__name__}). "
                           f"Is it running, and is `{self.model}` pulled?") from exc
        if r.status_code != 200:
            raise LLMError(f"Ollama {r.status_code}: {r.text[:300]}")
        payload = r.json()
        usage = {"input_tokens": payload.get("prompt_eval_count", 0), "output_tokens": payload.get("eval_count", 0)}
        return LLMResult(data=parse_json_object(payload.get("message", {}).get("content")),
                         provider=self.provider, model=self.model, usage=usage)

    async def aclose(self) -> None:
        await self._http.aclose()
