"""Google Gemini generateContent format."""

from __future__ import annotations

import json
from typing import ClassVar

from ..types import FINISH_REFUSED, FINISH_TRUNCATED, Message, ModelResponse, ProviderError, ToolCall, ToolSpec, Usage
from .base import ModelAdapter, as_arguments, merge_turn, token_count

REFUSED = ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY", "LANGUAGE")


class GeminiAdapter(ModelAdapter):
    FINISH_REASONS: ClassVar[dict[str, str]] = {
        "MAX_TOKENS": FINISH_TRUNCATED,
        **dict.fromkeys(REFUSED, FINISH_REFUSED),
    }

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
                if m.provider_kind == "gemini" and m.provider_blocks:
                    # replayed unchanged: thought parts and their signatures must come back exactly as sent
                    parts = [dict(p) for p in m.provider_blocks]
                else:
                    parts = [{"text": m.content}] if m.content else []
                    for c in m.tool_calls:
                        parts.append({"functionCall": {"name": c.name, "args": c.arguments}})
                if parts:  # an empty model turn is dropped, never sent as an empty text part
                    merge_turn(out, "model", "parts", parts)
                continue
            if out and out[-1]["role"] == "user":
                merge_turn(out, "user", "parts", [{"text": m.content}])
            else:
                out.append({"role": "user", "parts": [{"text": m.content}]})
        return out

    def _parse_response(self, model: str, data: dict) -> ModelResponse:
        blocked = (data.get("promptFeedback") or {}).get("blockReason")
        if blocked and not data.get("candidates"):
            # the prompt itself was refused: no candidate comes back, only the reason
            return ModelResponse(
                text="",
                tool_calls=[],
                usage=Usage(),
                model=model,
                provider=self.config.name,
                stop_reason=str(blocked),
                finish=FINISH_REFUSED,
            )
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
            provider_blocks=[
                p for p in parts if isinstance(p, dict) and (p.get("text") or len(p) > 1 or "text" not in p)
            ]
            or None,
        )
