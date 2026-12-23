"""OpenAI chat-completions format.

OpenAI, vLLM, Ollama, llama.cpp, Together, Mistral and any compatible endpoint that takes a bearer token.
"""

from __future__ import annotations

import json
from typing import ClassVar

import httpx

from ..types import (
    FINISH_COMPLETE,
    FINISH_REFUSED,
    FINISH_TRUNCATED,
    Message,
    ModelResponse,
    ProviderError,
    ToolCall,
    ToolSpec,
    Usage,
)
from .base import ModelAdapter, ProviderConfig, as_arguments, token_count


class OpenAICompatAdapter(ModelAdapter):
    FINISH_REASONS: ClassVar[dict[str, str]] = {"length": FINISH_TRUNCATED, "content_filter": FINISH_REFUSED}
    # the server gave up part-way: what came back is not an answer, so the call failed and may be tried again
    FAILED_REASONS: ClassVar[frozenset[str]] = frozenset({"insufficient_system_resource", "abort", "aborted", "error"})
    # Reasoning a server returns beside `content`. A server that thinks may refuse (400) a request whose earlier
    # assistant turns come back without it, so it is replayed to the provider that sent it. A server that asks for it
    # on every turn, other models' too, is told apart by the provider's `reasoning_field`, or once it has sent some.
    REPLAY_FIELDS: ClassVar[tuple[str, ...]] = ("reasoning_content", "reasoning", "reasoning_details")

    def __init__(self, config: ProviderConfig, client: httpx.Client | None = None) -> None:
        super().__init__(config, client)
        self._reasons: dict[str, set[str]] = {}  # model -> the reasoning fields its replies have carried

    def _build_request(
        self, model: str, messages: list[Message], tools: list[ToolSpec], max_tokens: int
    ) -> tuple[str, dict, dict]:
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body: dict = {"model": model, "messages": self._messages(model, messages), "max_tokens": max_tokens}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in tools
            ]
            body["tool_choice"] = "auto"
        return url, headers, body

    def _messages(self, model: str, messages: list[Message]) -> list[dict]:
        own = [m.replay for m in messages if m.replay and m.provider == self.config.name]
        declared = {self.config.reasoning_field} if self.config.reasoning_field else set()
        fields = declared.union(self._reasons.get(model, ()), *own)
        out = []
        for m in messages:
            d = self._message(m)
            if m.role == "assistant" and fields:
                # a turn this provider did not write (another model's, or the harness's own words) had no reasoning
                kept = m.replay if m.replay and m.provider == self.config.name else {}
                d |= {f: kept.get(f, [] if f == "reasoning_details" else "") for f in sorted(fields)}
            out.append(d)
        return out

    @staticmethod
    def _message(m: Message) -> dict:
        if m.role == "tool":
            return {"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content}
        out: dict = {"role": m.role, "content": m.content}
        if m.tool_calls:
            out["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                for c in m.tool_calls
            ]
        return out

    def _parse_response(self, model: str, data: dict) -> ModelResponse:
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("bad_response", f"unexpected response shape: {str(data)[:200]}") from exc
        if not isinstance(msg, dict):
            raise ProviderError("bad_response", f"message is not an object: {str(msg)[:200]}")
        stop = choice.get("finish_reason") or ""
        if stop in self.FAILED_REASONS:
            raise ProviderError("server", f"the provider stopped before finishing its reply ({stop})")
        replay = {f: msg[f] for f in self.REPLAY_FIELDS if msg.get(f)}
        if replay:
            self._reasons.setdefault(model, set()).update(replay)
        calls: list[ToolCall] = []
        for c in msg.get("tool_calls") or []:
            raw = c["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                args = {"_unparsed": raw}
            calls.append(
                ToolCall(
                    id=str(c.get("id") or f"call_{len(calls)}"),
                    name=str(c["function"]["name"]),
                    arguments=as_arguments(args),
                )
            )
        u = data.get("usage") or {}
        usage = Usage(
            input_tokens=token_count(u.get("prompt_tokens")), output_tokens=token_count(u.get("completion_tokens"))
        )
        content = msg.get("content") or ""
        if not isinstance(content, str):
            raise ProviderError("bad_response", "message content is not text")
        return ModelResponse(
            text=content,
            tool_calls=calls,
            usage=usage,
            model=model,
            provider=self.config.name,
            stop_reason=stop,
            replay=replay or None,
            finish=FINISH_REFUSED if msg.get("refusal") else FINISH_COMPLETE,
        )
