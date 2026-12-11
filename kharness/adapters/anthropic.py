"""Anthropic Messages API format."""

from __future__ import annotations

from ..types import Message, ModelResponse, ProviderError, ToolCall, ToolSpec, Usage
from .base import ModelAdapter, as_arguments, token_count

API_VERSION = "2023-06-01"


class AnthropicAdapter(ModelAdapter):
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

    @staticmethod
    def _messages(messages: list[Message]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                # consecutive tool results go in one user turn
                if (
                    out
                    and out[-1]["role"] == "user"
                    and isinstance(out[-1]["content"], list)
                    and all(b.get("type") == "tool_result" for b in out[-1]["content"])
                ):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
                continue
            if m.role == "assistant":
                blocks: list[dict] = []
                if m.content:
                    blocks.append({"type": "text", "text": m.content})
                for c in m.tool_calls:
                    blocks.append({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments})
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
                continue
            out.append({"role": "user", "content": m.content})
        return out

    def _parse_response(self, model: str, data: dict) -> ModelResponse:
        if not isinstance(data.get("content"), list):
            raise ProviderError("bad_response", f"unexpected response shape: {str(data)[:200]}")
        text_parts, calls = [], []
        for block in data["content"]:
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
        )
