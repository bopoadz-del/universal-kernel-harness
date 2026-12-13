"""Anthropic Messages API format."""

from __future__ import annotations

from typing import ClassVar

from ..types import FINISH_REFUSED, FINISH_TRUNCATED, Message, ModelResponse, ProviderError, ToolCall, ToolSpec, Usage
from .base import ModelAdapter, as_arguments, merge_turn, token_count

API_VERSION = "2023-06-01"


class AnthropicAdapter(ModelAdapter):
    FINISH_REASONS: ClassVar[dict[str, str]] = {
        "max_tokens": FINISH_TRUNCATED,
        "model_context_window_exceeded": FINISH_TRUNCATED,
        "refusal": FINISH_REFUSED,
    }

    def _build_request(
        self, model: str, messages: list[Message], tools: list[ToolSpec], max_tokens: int
    ) -> tuple[str, dict, dict]:
        url = self.config.base_url.rstrip("/") + "/v1/messages"
        headers = {"Content-Type": "application/json", "anthropic-version": API_VERSION}
        key = self.config.api_key()
        if key:
            headers["x-api-key"] = key
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        body: dict = {"model": model, "max_tokens": max_tokens, "messages": self._messages(messages)}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools
            ]
        return url, headers, body

    @classmethod
    def _messages(cls, messages: list[Message]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                merge_turn(out, "user", "content", [block])
                continue
            if m.role == "assistant":
                if m.provider_kind == "anthropic" and m.provider_blocks:
                    # replayed unchanged: thinking blocks and their signatures must come back exactly as sent
                    blocks = [dict(b) for b in m.provider_blocks]
                else:
                    blocks = [{"type": "text", "text": m.content}] if m.content else []
                    for c in m.tool_calls:
                        blocks.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})
                if blocks:  # an empty assistant turn is dropped, never sent as an empty text block
                    merge_turn(out, "assistant", "content", blocks)
                continue
            if out and out[-1]["role"] == "user":
                if m.content:
                    merge_turn(out, "user", "content", [{"type": "text", "text": m.content}])
            else:
                out.append({"role": "user", "content": m.content})
        return out

    def _parse_response(self, model: str, data: dict) -> ModelResponse:
        if not isinstance(data.get("content"), list):
            raise ProviderError("bad_response", f"unexpected response shape: {str(data)[:200]}")
        text_parts, calls = [], []
        kept: list[dict] = []
        for block in data["content"]:
            if isinstance(block, dict) and block.get("type") and (block.get("type") != "text" or block.get("text")):
                kept.append(block)
            if block.get("type") == "text":
                text_parts.append(str(block.get("text", "")))
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(
                        id=str(block["id"]), name=str(block["name"]), arguments=as_arguments(block.get("input") or {})
                    )
                )
        u = data.get("usage") or {}
        usage = Usage(
            input_tokens=token_count(u.get("input_tokens")), output_tokens=token_count(u.get("output_tokens"))
        )
        return ModelResponse(
            text="".join(text_parts),
            tool_calls=calls,
            usage=usage,
            model=model,
            provider=self.config.name,
            stop_reason=data.get("stop_reason") or "",
            provider_blocks=kept or None,
        )
