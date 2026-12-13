"""OpenAI chat-completions format.

OpenAI, vLLM, Ollama, llama.cpp, Together, Mistral and any compatible endpoint that takes a bearer token.
"""

from __future__ import annotations

import json
from typing import ClassVar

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
from .base import ModelAdapter, as_arguments, token_count


class OpenAICompatAdapter(ModelAdapter):
    FINISH_REASONS: ClassVar[dict[str, str]] = {"length": FINISH_TRUNCATED, "content_filter": FINISH_REFUSED}

    def _build_request(
        self, model: str, messages: list[Message], tools: list[ToolSpec], max_tokens: int
    ) -> tuple[str, dict, dict]:
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body: dict = {"model": model, "messages": [self._message(m) for m in messages], "max_tokens": max_tokens}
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
            stop_reason=choice.get("finish_reason") or "",
            finish=FINISH_REFUSED if msg.get("refusal") else FINISH_COMPLETE,
        )
