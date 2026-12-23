"""The adapter contract: one standard request and response for every provider."""

from __future__ import annotations

import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import ClassVar

import httpx

from ..types import FINISH_COMPLETE, Message, ModelResponse, ProviderError, ToolSpec


@dataclass
class ProviderConfig:
    name: str
    kind: str  # "openai_compat" | "anthropic" | "gemini"
    base_url: str
    api_key_env: str | None = None  # env var holding the key; None for keyless local servers
    timeout: float = 120.0
    extra_headers: dict[str, str] = field(default_factory=dict)
    # openai_compat: the message field this provider demands on every earlier assistant turn, its own reasoning
    reasoning_field: str | None = None

    def available(self) -> bool:
        """True when the provider can be called: keyless, or its key is set in the environment."""
        return not self.api_key_env or bool(os.environ.get(self.api_key_env))

    def api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        key = os.environ.get(self.api_key_env)
        if not key:
            raise ProviderError("auth", f"environment variable {self.api_key_env} is not set for provider {self.name}")
        return key


class ModelAdapter(ABC):
    # The provider's stop reasons that mean anything other than a complete reply, mapped onto types.FINISHES.
    FINISH_REASONS: ClassVar[dict[str, str]] = {}

    def __init__(self, config: ProviderConfig, client: httpx.Client | None = None):
        self.config = config
        self.client = client or httpx.Client(timeout=config.timeout)

    def available(self) -> bool:
        return self.config.available()

    @abstractmethod
    def _build_request(
        self, model: str, messages: list[Message], tools: list[ToolSpec], max_tokens: int
    ) -> tuple[str, dict, dict]:
        """Return (url, headers, json body)."""

    @abstractmethod
    def _parse_response(self, model: str, data: dict) -> ModelResponse: ...

    def finish_for(self, stop_reason: str) -> str:
        return self.FINISH_REASONS.get(stop_reason, FINISH_COMPLETE)

    def complete(
        self,
        model: str,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        max_tokens: int = 4096,
        timeout: float | None = None,
        request_fields: dict | None = None,
    ) -> ModelResponse:
        """One request. timeout, when given, caps this call below the provider's own timeout (a turn deadline).

        request_fields are the model profile's own additions to the request body (see merge_fields).
        """
        url, headers, body = self._build_request(model, messages, tools or [], max_tokens)
        body = merge_fields(body, request_fields or {})
        headers = {**headers, **self.config.extra_headers}
        limit = self.config.timeout if timeout is None else max(0.001, min(self.config.timeout, timeout))
        started = time.monotonic()
        try:
            resp = self.client.post(url, headers=headers, json=body, timeout=limit)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", str(exc)) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("network", str(exc)) from exc
        if resp.status_code >= 400:
            raise error_from_status(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise ProviderError("bad_response", f"non-JSON response: {resp.text[:200]}") from exc
        if not isinstance(data, dict):
            raise ProviderError("bad_response", f"response is not a JSON object: {str(data)[:200]}")
        try:
            result = self._parse_response(model, data)
        except ProviderError:
            raise
        except (KeyError, AttributeError, TypeError, IndexError, ValueError) as exc:
            raise ProviderError(
                "bad_response", f"malformed response ({type(exc).__name__}: {exc}): {str(data)[:200]}"
            ) from exc
        result.usage.seconds = time.monotonic() - started
        if result.finish == FINISH_COMPLETE:  # a parser that saw a refusal directly has already said so
            result.finish = self.finish_for(result.stop_reason)
        result.provider_kind = self.config.kind
        return result


def error_from_status(resp: httpx.Response) -> ProviderError:
    """The ProviderError kind for an HTTP error status (rate_limit, auth, timeout, server, bad_request)."""
    status = resp.status_code
    text = resp.text[:500]
    retry_after = None
    if "retry-after" in resp.headers:
        try:
            retry_after = float(resp.headers["retry-after"])
        except ValueError:
            retry_after = None
    if status == 429:
        return ProviderError("rate_limit", text, status, retry_after)
    if status in (401, 403):
        return ProviderError("auth", text, status)
    if status in (408, 504):
        return ProviderError("timeout", text, status)
    if status >= 500:
        return ProviderError("server", text, status, retry_after)
    return ProviderError("bad_request", text, status)


def build_adapter(config: ProviderConfig, client: httpx.Client | None = None) -> ModelAdapter:
    from .anthropic import AnthropicAdapter
    from .gemini import GeminiAdapter
    from .openai_compat import OpenAICompatAdapter

    kinds: dict[str, type[ModelAdapter]] = {
        "openai_compat": OpenAICompatAdapter,
        "anthropic": AnthropicAdapter,
        "gemini": GeminiAdapter,
    }
    if config.kind not in kinds:
        raise ValueError(f"unknown provider kind {config.kind!r}; expected one of {sorted(kinds)}")
    return kinds[config.kind](config, client)


def merge_fields(body: dict, fields: dict) -> dict:
    """The request body with a profile's own fields: an object is merged into, null removes a field, else it is set."""
    out = dict(body)
    for name, value in fields.items():
        if value is None:
            out.pop(name, None)
        elif isinstance(value, dict) and isinstance(out.get(name), dict):
            out[name] = merge_fields(out[name], value)
        else:
            out[name] = value
    return out


def merge_turn(out: list[dict], role: str, key: str, blocks: list[dict]) -> None:
    """Append a turn, merging it into the previous turn of the same role so roles still alternate."""
    if out and out[-1]["role"] == role:
        prev = out[-1][key]
        if isinstance(prev, str):
            prev = [{"type": "text", "text": prev}] if prev else []
        out[-1][key] = [*prev, *blocks]
    else:
        out.append({"role": role, key: blocks})


def as_arguments(raw: object) -> dict:
    """Tool-call arguments as a dict. Anything else is kept under one key so argument validation rejects it."""
    return raw if isinstance(raw, dict) else {"_not_an_object": raw}


def token_count(value: object) -> int:
    """A usage count from a provider response; anything that is not a non-negative integer counts as 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
