import json

import httpx
import pytest

from kharness.adapters import AnthropicAdapter, GeminiAdapter, OpenAICompatAdapter, ProviderConfig
from kharness.router import ModelProfile, ModelRouter
from kharness.types import Message, PolicyError, ProviderError, ToolCall, ToolSpec

TOOLS = [ToolSpec("read_rows", "read", {"type": "object", "properties": {"file_id": {"type": "string"}}})]
CONVO = [
    Message("system", "rules"),
    Message("user", "q"),
    Message("assistant", "", [ToolCall("t1", "read_rows", {"file_id": "f1"})]),
    Message("tool", '{"rows": []}', tool_call_id="t1", tool_name="read_rows"),
]


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_openai_compatible(monkeypatch):
    monkeypatch.setenv("K", "secret")
    sent = {}

    def handler(req):
        sent["url"], sent["auth"], sent["body"] = (
            str(req.url),
            req.headers.get("authorization"),
            json.loads(req.content),
        )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "x1",
                                    "type": "function",
                                    "function": {"name": "read_rows", "arguments": '{"file_id": "f2"}'},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    a = OpenAICompatAdapter(ProviderConfig("oa", "openai_compat", "http://local:8000/v1", "K"), client(handler))
    r = a.complete("m", CONVO, TOOLS)
    assert sent["url"] == "http://local:8000/v1/chat/completions" and sent["auth"] == "Bearer secret"
    assert sent["body"]["messages"][2]["tool_calls"][0]["function"]["name"] == "read_rows"
    assert sent["body"]["messages"][3] == {"role": "tool", "tool_call_id": "t1", "content": '{"rows": []}'}
    assert r.tool_calls[0].arguments == {"file_id": "f2"} and r.usage.input_tokens == 11


def test_keyless_local_server():
    a = OpenAICompatAdapter(
        ProviderConfig("ollama", "openai_compat", "http://localhost:11434/v1"),
        client(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})),
    )
    assert a.complete("llama", [Message("user", "q")]).text == "hi"


def test_anthropic(monkeypatch):
    monkeypatch.setenv("AK", "k")
    sent = {}

    def handler(req):
        sent["body"], sent["key"] = json.loads(req.content), req.headers.get("x-api-key")
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "ok"},
                    {"type": "tool_use", "id": "tu1", "name": "read_rows", "input": {"file_id": "f3"}},
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 7, "output_tokens": 2},
            },
        )

    a = AnthropicAdapter(ProviderConfig("an", "anthropic", "https://api.example", "AK"), client(handler))
    r = a.complete("claude", CONVO, TOOLS)
    b = sent["body"]
    assert b["system"] == "rules" and sent["key"] == "k"
    assert b["messages"][1]["content"][0]["type"] == "tool_use"
    assert b["messages"][2]["content"][0] == {"type": "tool_result", "tool_use_id": "t1", "content": '{"rows": []}'}
    assert b["tools"][0]["input_schema"]["type"] == "object"
    assert r.text == "ok" and r.tool_calls[0].id == "tu1"


def test_gemini(monkeypatch):
    monkeypatch.setenv("GK", "g")
    sent = {}

    def handler(req):
        sent["url"], sent["body"] = str(req.url), json.loads(req.content)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"functionCall": {"name": "read_rows", "args": {"file_id": "f4"}}}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 5},
            },
        )

    a = GeminiAdapter(ProviderConfig("ge", "gemini", "https://g.example", "GK"), client(handler))
    r = a.complete("gemini-x", CONVO, TOOLS)
    assert sent["url"].endswith("/v1beta/models/gemini-x:generateContent")
    assert sent["body"]["systemInstruction"]["parts"][0]["text"] == "rules"
    assert sent["body"]["contents"][2]["parts"][0]["functionResponse"]["name"] == "read_rows"
    assert r.tool_calls[0].name == "read_rows" and r.tool_calls[0].arguments == {"file_id": "f4"}


def test_errors_are_standard():
    a = OpenAICompatAdapter(
        ProviderConfig("oa", "openai_compat", "http://x"),
        client(lambda req: httpx.Response(429, headers={"retry-after": "2"}, text="slow down")),
    )
    with pytest.raises(ProviderError) as e:
        a.complete("m", [Message("user", "q")])
    assert e.value.kind == "rate_limit" and e.value.retry_after == 2 and e.value.retryable


class Flaky:
    def __init__(self, fail_times, kind="server"):
        self.n = fail_times
        self.kind = kind
        self.calls = 0
        self.ready = True

    def available(self):
        return self.ready

    def complete(self, model, messages, tools=None, max_tokens=4096):
        from kharness.types import ModelResponse, Usage

        self.calls += 1
        if self.n:
            self.n -= 1
            raise ProviderError(self.kind, "boom")
        return ModelResponse("done", [], Usage(1000, 1000), model, "p")


def test_router_retry_fallback_residency_and_allowlist():
    a, b = Flaky(5), Flaky(0)
    profiles = [
        ModelProfile("A", "pa", "ma", output_cost_per_mtok=10.0),
        ModelProfile("B", "pb", "mb", data_classes={"internal", "restricted"}, input_cost_per_mtok=1.0),
    ]
    r = ModelRouter(
        {"pa": a, "pb": b}, profiles, {"orchestrator": ["A", "B"]}, {"pa", "pb"}, max_retries=2, sleep=lambda s: None
    )
    resp, prof = r.complete("orchestrator", [Message("user", "q")], [], {"internal"})
    assert prof.name == "B" and a.calls == 3 and resp.usage.cost == pytest.approx(0.001)
    assert [p.name for p in r.candidates("orchestrator", {"restricted"})] == ["B"]
    r2 = ModelRouter({"pa": a, "pb": b}, profiles, {"orchestrator": ["A", "B"]}, {"pa"})
    with pytest.raises(PolicyError):
        r2.candidates("orchestrator", {"restricted"})
    # a provider whose key is not configured is skipped without spending retries
    a.ready = False
    a.calls = 0
    resp, prof = r.complete("orchestrator", [Message("user", "q")], [], {"internal"})
    assert prof.name == "B" and a.calls == 0


MALFORMED = {
    "openai": [
        {"choices": []},
        {"choices": [{"message": "hello"}]},
        {"choices": [{"message": {"tool_calls": [{"id": "x"}]}}]},
        {"choices": [{"message": {"content": ["not", "text"]}}]},
        ["not", "an", "object"],
    ],
    "anthropic": [
        {"type": "error"},
        {"content": "text"},
        {"content": [{"type": "tool_use", "name": "read_rows"}]},
        {"content": ["oops"]},
    ],
    "gemini": [
        {"candidates": []},
        {"candidates": [{"content": {"parts": [{"functionCall": {"args": {}}}]}}]},
        {"candidates": [{"content": "parts"}]},
        {"promptFeedback": {"blockReason": "SAFETY"}},
    ],
}
ADAPTERS = {
    "openai": lambda c: OpenAICompatAdapter(ProviderConfig("p", "openai_compat", "http://x"), c),
    "anthropic": lambda c: AnthropicAdapter(ProviderConfig("p", "anthropic", "http://x"), c),
    "gemini": lambda c: GeminiAdapter(ProviderConfig("p", "gemini", "http://x"), c),
}


@pytest.mark.parametrize(("kind", "body"), [(k, b) for k, bodies in MALFORMED.items() for b in bodies])
def test_malformed_provider_response_is_a_provider_error(kind, body):
    a = ADAPTERS[kind](client(lambda req: httpx.Response(200, json=body)))
    with pytest.raises(ProviderError) as e:
        a.complete("m", [Message("user", "q")])
    assert e.value.kind == "bad_response" and not e.value.retryable


def test_non_json_body_is_bad_response():
    a = ADAPTERS["openai"](client(lambda req: httpx.Response(200, text="<html>gateway</html>")))
    with pytest.raises(ProviderError, match="non-JSON") as e:
        a.complete("m", [Message("user", "q")])
    assert e.value.kind == "bad_response"


def test_tool_arguments_that_are_not_an_object_are_kept_for_validation():
    body = {
        "choices": [{"message": {"tool_calls": [{"id": "1", "function": {"name": "grep", "arguments": "[1, 2]"}}]}}]
    }
    r = ADAPTERS["openai"](client(lambda req: httpx.Response(200, json=body))).complete("m", [Message("user", "q")])
    assert r.tool_calls[0].arguments == {"_not_an_object": [1, 2]}


def test_router_falls_back_when_a_provider_answers_garbage():
    garbage = OpenAICompatAdapter(
        ProviderConfig("pa", "openai_compat", "http://x"), client(lambda req: httpx.Response(200, json={"choices": 5}))
    )
    good = Flaky(0)
    r = ModelRouter(
        {"pa": garbage, "pb": good},
        [ModelProfile("A", "pa", "ma"), ModelProfile("B", "pb", "mb")],
        {"orchestrator": ["A", "B"]},
        {"pa", "pb"},
        sleep=lambda s: None,
    )
    resp, prof = r.complete("orchestrator", [Message("user", "q")], [], {"internal"})
    assert prof.name == "B" and resp.text == "done" and good.calls == 1
