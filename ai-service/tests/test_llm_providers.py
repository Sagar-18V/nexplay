"""Each adapter's exact request and how it reports failures; the cache wrapper. No network."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.agents.routing.model import ROUTING_SCHEMA
from app.cache import Cache, MemoryBackend
from app.llm.anthropic_llm import FALLBACK_BETA, AnthropicLLM
from app.llm.base import CachedLLM, LLMError
from app.llm.fake import ScriptedLLM
from app.llm.ollama import OllamaLLM
from app.llm.openai_compat import OpenAICompatLLM

ANSWER = {"decision": "no_change", "weights": {}, "rationale": "nothing to change here at all"}


def run(llm, **kw):
    args = {"system": "sys", "user": "usr", "schema": ROUTING_SCHEMA, "schema_name": "routing_proposal"} | kw
    return asyncio.run(llm.complete_json(**args))


class Recorder:
    def __init__(self, status=200, body=None, error=None):
        self.requests, self.status, self.body, self.error = [], status, body, error

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return httpx.Response(self.status, json=self.body)


# ---------------------------------------------------------------- ollama
def test_ollama_sends_schema_as_format_and_parses_message():
    rec = Recorder(body={"message": {"content": json.dumps(ANSWER)}, "prompt_eval_count": 50, "eval_count": 20})
    llm = OllamaLLM("http://ollama:11434", "llama3.1:8b", timeout_s=5, temperature=0.0,
                    transport=httpx.MockTransport(rec))
    result = run(llm)
    (req,) = rec.requests
    body = json.loads(req.content)
    assert req.url.path == "/api/chat"
    assert body["model"] == "llama3.1:8b" and body["stream"] is False and body["format"] == ROUTING_SCHEMA
    assert body["options"] == {"temperature": 0.0}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert result.data == ANSWER and result.usage == {"input_tokens": 50, "output_tokens": 20}


@pytest.mark.parametrize("rec, message", [
    (Recorder(error=httpx.ConnectError("refused")), "Ollama unreachable"),
    (Recorder(status=404, body={"error": "model 'x' not found"}), "Ollama 404"),
    (Recorder(body={"message": {"content": "not json"}}), "invalid JSON"),
    (Recorder(body={"message": {"content": "[1, 2]"}}), "not an object"),
])
def test_ollama_failures_are_llm_errors(rec, message):
    llm = OllamaLLM("http://ollama:11434", "m", timeout_s=5, temperature=0, transport=httpx.MockTransport(rec))
    with pytest.raises(LLMError, match=message):
        run(llm)


# ---------------------------------------------------------------- openai-compatible
def _openai(rec, key="sk-test"):
    return OpenAICompatLLM("https://api.groq.test/openai/v1", key, "some-model", timeout_s=5, temperature=0,
                           transport=httpx.MockTransport(rec))


def test_openai_compatible_request_shape():
    rec = Recorder(body={"choices": [{"message": {"content": json.dumps(ANSWER)}, "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 7, "completion_tokens": 3}})
    result = run(_openai(rec))
    (req,) = rec.requests
    body = json.loads(req.content)
    assert req.url.path == "/openai/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test"
    assert body["response_format"] == {"type": "json_schema", "json_schema": {
        "name": "routing_proposal", "schema": ROUTING_SCHEMA, "strict": True}}
    assert result.data == ANSWER and result.usage == {"input_tokens": 7, "output_tokens": 3}


def test_openai_compatible_without_key_sends_no_auth_header():
    rec = Recorder(body={"choices": [{"message": {"content": "{}"}}]})
    run(_openai(rec, key=None))
    assert "authorization" not in rec.requests[0].headers


@pytest.mark.parametrize("choice, message", [
    ({"message": {"refusal": "no"}}, "refused"),
    ({"message": {"content": "{\"a\""}, "finish_reason": "length"}, "output limit"),
])
def test_openai_refusal_and_truncation(choice, message):
    with pytest.raises(LLMError, match=message):
        run(_openai(Recorder(body={"choices": [choice]})))


# ---------------------------------------------------------------- anthropic
class FakeAnthropic:
    def __init__(self, response):
        self.kwargs = None
        self.response = response
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response

    async def close(self):
        pass


def _claude_response(stop_reason="end_turn", text=json.dumps(ANSWER)):
    return SimpleNamespace(stop_reason=stop_reason, stop_details=SimpleNamespace(category="cyber"),
                           model="claude-opus-5-5", content=[SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=11, output_tokens=5))


def test_anthropic_uses_structured_output_adaptive_thinking_and_fallbacks():
    client = FakeAnthropic(_claude_response())
    result = run(AnthropicLLM("claude-opus-5-5", timeout_s=5, effort="high", client=client))
    kw = client.kwargs
    assert kw["model"] == "claude-opus-5-5" and kw["thinking"] == {"type": "adaptive"}
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["output_config"] == {"effort": "high", "format": {"type": "json_schema", "schema": ROUTING_SCHEMA}}
    assert kw["system"] == "sys" and kw["messages"] == [{"role": "user", "content": "usr"}]
    assert result.data == ANSWER and result.usage == {"input_tokens": 11, "output_tokens": 5}


@pytest.mark.parametrize("stop_reason, message", [("refusal", "declined"), ("max_tokens", "max_tokens")])
def test_anthropic_refusal_and_truncation(stop_reason, message):
    with pytest.raises(LLMError, match=message):
        run(AnthropicLLM("claude-opus-5-5", timeout_s=5, effort="high", client=FakeAnthropic(_claude_response(stop_reason))))


# ---------------------------------------------------------------- cache wrapper
def test_cached_llm_reuses_identical_requests_only():
    inner = ScriptedLLM([ANSWER, {**ANSWER, "rationale": "a different answer entirely"}])
    llm = CachedLLM(inner, Cache(MemoryBackend(), "t:"), ttl_s=60)
    first, second = run(llm), run(llm)
    assert (first.cached, second.cached) == (False, True) and second.data == first.data
    assert len(inner.calls) == 1
    third = run(llm, user="different data")
    assert third.cached is False and len(inner.calls) == 2


def test_failures_are_not_cached():
    inner = ScriptedLLM([LLMError("boom"), ANSWER])
    llm = CachedLLM(inner, Cache(MemoryBackend(), "t:"), ttl_s=60)
    with pytest.raises(LLMError):
        run(llm)
    assert run(llm).data == ANSWER
