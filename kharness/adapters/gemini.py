"""Google Gemini generateContent format."""

from __future__ import annotations

import json

from ..types import Message, ModelResponse, ProviderError, ToolCall, ToolSpec, Usage
from .base import ModelAdapter, as_arguments, token_count


class GeminiAdapter(ModelAdapter):
    def _build_request(
        self, model: str, messages: list[Message], tools: list[ToolSpec], max_tokens: int
    ) -> tuple[str, dict, dict]:
        url = self.config.base_url.rstrip("/") + f"/v1beta/models/{model}:generateContent"
        headers = {"Content-Type": "application/json"}
        key = self.config.api_key()
        if key:
            headers["x-goog-api-key"] = key
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        body: dict = {"contents": self._contents(messages), "generationConfig": {"maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {"name": t.name, "description": t.description, "parameters": t.parameters} for t in tools
                    ]
                }
            ]
        return url, headers, body

    @staticmethod
    def _contents(messages: list[Message]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "tool":
                try:
                    payload = json.loads(m.content)
                    if not isinstance(payload, dict):
                        payload = {"result": payload}
                except json.JSONDecodeError:
                    payload = {"result": m.content}
                part = {"functionResponse": {"name": m.tool_name or "tool", "response": payload}}
                if out and out[-1]["role"] == "user" and all("functionResponse" in p for p in out[-1]["parts"]):
                    out[-1]["parts"].append(part)
                else:
                    out.append({"role": "user", "parts": [part]})
                continue
            if m.role == "assistant":
                parts: list[dict] = []
                if m.content:
                    parts.append({"text": m.content})
                for c in m.tool_calls:
                    parts.append({"functionCall": {"name": c.name, "args": c.arguments}})
                out.append({"role": "model", "parts": parts or [{"text": ""}]})
                continue
            out.append({"role": "user", "parts": [{"text": m.content}]})
        return out

    def _parse_response(self, model: str, data: dict) -> ModelResponse:
        try:
            cand = data["candidates"][0]
            parts = cand.get("content", {}).get("parts", [])
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("bad_response", f"unexpected response shape: {str(data)[:200]}") from exc
        text, calls = [], []
        for i, p in enumerate(parts):
            if "text" in p:
                text.append(str(p["text"]))
            elif "functionCall" in p:
                fc = p["functionCall"]
                calls.append(
                    ToolCall(
                        id=f"gemini_{i}_{fc['name']}",
                        name=str(fc["name"]),
                        arguments=as_arguments(fc.get("args") or {}),
                    )
                )
        u = data.get("usageMetadata") or {}
        usage = Usage(
            input_tokens=token_count(u.get("promptTokenCount")),
            output_tokens=token_count(u.get("candidatesTokenCount")),
        )
        return ModelResponse(
            text="".join(text),
            tool_calls=calls,
            usage=usage,
            model=model,
            provider=self.config.name,
            stop_reason=cand.get("finishReason") or "",
        )
