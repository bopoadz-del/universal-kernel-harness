"""Stop reasons are mapped, provider blocks are replayed unchanged, and no empty text block is ever sent."""

import json

import httpx
import pytest

from kharness.adapters import AnthropicAdapter, GeminiAdapter, OpenAICompatAdapter, ProviderConfig
from kharness.types import FINISH_COMPLETE, FINISH_REFUSED, FINISH_TRUNCATED, Message, ToolCall


def _adapter(kind, body, sent=None):
    def handler(req):
        if sent is not None:
            sent.append(json.loads(req.content))
        return httpx.Response(200, json=body)

    c = httpx.Client(transport=httpx.MockTransport(handler))
    cls = {"openai_compat": OpenAICompatAdapter, "anthropic": AnthropicAdapter, "gemini": GeminiAdapter}[kind]
    return cls(ProviderConfig("p", kind, "http://x"), c)


def _anthropic(stop):
    return {"content": [{"type": "text", "text": "partial"}], "stop_reason": stop}


def _openai(stop, **msg):
    return {"choices": [{"finish_reason": stop, "message": {"content": "partial", **msg}}]}


def _gemini(stop):
    return {"candidates": [{"finishReason": stop, "content": {"parts": [{"text": "partial"}]}}]}


@pytest.mark.parametrize(
    ("kind", "body", "finish"),
    [
        ("anthropic", _anthropic("max_tokens"), FINISH_TRUNCATED),
        ("anthropic", _anthropic("model_context_window_exceeded"), FINISH_TRUNCATED),
        ("anthropic", _anthropic("refusal"), FINISH_REFUSED),
        ("anthropic", _anthropic("end_turn"), FINISH_COMPLETE),
        ("openai_compat", _openai("length"), FINISH_TRUNCATED),
        ("openai_compat", _openai("content_filter"), FINISH_REFUSED),
        ("openai_compat", _openai("stop", refusal="I can't help with that."), FINISH_REFUSED),
        ("openai_compat", _openai("stop"), FINISH_COMPLETE),
        ("gemini", _gemini("MAX_TOKENS"), FINISH_TRUNCATED),
        ("gemini", _gemini("SAFETY"), FINISH_REFUSED),
        ("gemini", _gemini("RECITATION"), FINISH_REFUSED),
        ("gemini", {"promptFeedback": {"blockReason": "OTHER"}}, FINISH_REFUSED),
        ("gemini", _gemini("STOP"), FINISH_COMPLETE),
    ],
)
def test_stop_reasons_are_mapped(kind, body, finish):
    resp = _adapter(kind, body).complete("m", [Message("user", "q")])
    assert resp.finish == finish and resp.provider_kind == kind


THINKING = [
    {"type": "thinking", "thinking": "work it out", "signature": "sig-1"},
    {"type": "redacted_thinking", "data": "opaque"},
    {"type": "tool_use", "id": "t1", "name": "read_rows", "input": {"file_id": "f1"}},
]


@pytest.mark.parametrize("blocks", [THINKING, [{"type": "thinking", "thinking": "x", "signature": "s"}, *THINKING[2:]]])
def test_anthropic_thinking_blocks_are_replayed_unchanged(blocks):
    sent: list[dict] = []
    a = _adapter("anthropic", {"content": blocks, "stop_reason": "tool_use"}, sent)
    first = a.complete("m", [Message("user", "q")])
    convo = [
        Message("user", "q"),
        first.as_message(),
        Message("tool", '{"rows": []}', tool_call_id="t1", tool_name="read_rows"),
    ]
    a.complete("m", convo)
    assert sent[-1]["messages"][1] == {"role": "assistant", "content": blocks}


@pytest.mark.parametrize("kind", ["anthropic", "gemini"])
@pytest.mark.parametrize("empty", [Message("assistant", ""), Message("assistant", "", provider_blocks=[])])
def test_an_empty_assistant_turn_is_never_sent_as_an_empty_text_block(kind, empty):
    sent: list[dict] = []
    body = _anthropic("end_turn") if kind == "anthropic" else _gemini("STOP")
    a = _adapter(kind, body, sent)
    a.complete("m", [Message("user", "first"), empty, Message("user", "second")])
    turns = sent[-1]["messages" if kind == "anthropic" else "contents"]
    key = "content" if kind == "anthropic" else "parts"
    assert len(turns) == 1 and turns[0]["role"] == "user"
    flat = json.dumps(turns)
    assert "first" in flat and "second" in flat
    for t in turns:
        blocks = t[key] if isinstance(t[key], list) else [{"text": t[key]}]
        assert all(b.get("text", "x") for b in blocks)


@pytest.mark.parametrize(
    "parts",
    [
        [{"text": "", "thoughtSignature": "sig"}, {"functionCall": {"name": "read_rows", "args": {"file_id": "f"}}}],
        [{"functionCall": {"name": "grep", "args": {"pattern": "a"}}, "thoughtSignature": "sig-2"}],
    ],
)
def test_gemini_thought_signatures_are_replayed_unchanged(parts):
    sent: list[dict] = []
    a = _adapter("gemini", {"candidates": [{"finishReason": "STOP", "content": {"parts": parts}}]}, sent)
    first = a.complete("m", [Message("user", "q")])
    name = first.tool_calls[0].name
    a.complete("m", [Message("user", "q"), first.as_message(), Message("tool", "{}", tool_call_id="x", tool_name=name)])
    assert sent[-1]["contents"][1] == {"role": "model", "parts": parts}


def test_blocks_from_another_provider_kind_are_not_replayed():
    sent: list[dict] = []
    a = _adapter("anthropic", _anthropic("end_turn"), sent)
    foreign = Message(
        "assistant",
        "",
        [ToolCall("t1", "grep", {"pattern": "a"})],
        provider_blocks=[{"functionCall": {"name": "grep"}}],
        provider_kind="gemini",
    )
    a.complete("m", [Message("user", "q"), foreign, Message("tool", "{}", tool_call_id="t1", tool_name="grep")])
    assert sent[-1]["messages"][1]["content"] == [
        {"type": "tool_use", "id": "t1", "name": "grep", "input": {"pattern": "a"}}
    ]
