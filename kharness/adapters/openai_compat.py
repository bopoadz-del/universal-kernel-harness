"""OpenAI chat-completions format: OpenAI, Azure OpenAI, vLLM, Ollama, llama.cpp, Together, Mistral and any compatible endpoint."""
from __future__ import annotations

import json

from ..types import Message, ModelResponse, ProviderError, ToolCall, ToolSpec, Usage
from .base import ModelAdapter


class OpenAICompatAdapter(ModelAdapter):
    def _build_request(self, model, messages, tools, max_tokens):
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        key = self.config.api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = {"model": model, "messages": [self._message(m) for m in messages], "max_tokens": max_tokens}
        if tools:
            body["tools"] = [
                {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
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

    def _parse_response(self, model, data):
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("server", f"unexpected response shape: {str(data)[:200]}") from exc
        calls = []
        for c in msg.get("tool_calls") or []:
            raw = c["function"].get("arguments") or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
            except json.JSONDecodeError:
                args = {"_unparsed": raw}
            calls.append(ToolCall(id=c.get("id") or f"call_{len(calls)}", name=c["function"]["name"], arguments=args))
        u = data.get("usage") or {}
        usage = Usage(input_tokens=u.get("prompt_tokens", 0), output_tokens=u.get("completion_tokens", 0))
        return ModelResponse(text=msg.get("content") or "", tool_calls=calls, usage=usage, model=model,
                             provider=self.config.name, stop_reason=choice.get("finish_reason") or "")
