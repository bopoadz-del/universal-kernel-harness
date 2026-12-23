"""Model profiles and routing.

Which model serves which role, under the enterprise's allowlist and data residency rules.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from .adapters.base import ModelAdapter
from .types import Message, ModelResponse, PolicyError, ProviderError, ToolSpec, whole_text

log = logging.getLogger("kharness.router")
REASON_CHARS = 200
_BEARER = re.compile(r"(?i)(bearer\s+|api[_-]?key[\"'=:\s]+|x-goog-api-key[\"'=:\s]+)[A-Za-z0-9._\-]{8,}")


def redact(text: str, secrets: list[str]) -> str:
    """Remove every known secret value and anything shaped like a bearer token or API key from `text`."""
    for value in secrets:
        if value and len(value) >= 4:
            text = text.replace(value, "[redacted]")
    return _BEARER.sub(lambda m: m.group(1) + "[redacted]", text)


MAX_BACKOFF_SECONDS = 30.0  # the longest any back-off sleeps, whatever Retry-After a provider sends
OUTPUT_RESERVE = 1024  # context tokens kept free for the reply when deciding whether a request fits a model
CHARS_PER_TOKEN = 3  # a deliberately high estimate of tokens per character of request text


def estimate_tokens(messages: list[Message], tools: list[ToolSpec]) -> int:
    """A cautious token estimate for a request: its message text, tool calls and tool schemas, in characters / 3."""
    chars = sum(
        len(m.content)
        + sum(len(c.name) + len(json.dumps(c.arguments)) for c in m.tool_calls)
        + (len(json.dumps(m.replay)) if m.replay else 0)
        for m in messages
    )
    chars += sum(len(t.name) + len(t.description) + len(json.dumps(t.parameters)) for t in tools)
    return chars // CHARS_PER_TOKEN + 1


@dataclass
class ModelProfile:
    name: str  # local name used in config, e.g. "claude-main"
    provider: str  # ProviderConfig.name
    model: str  # provider's model id
    context_tokens: int = 128_000
    supports_tools: bool = True
    data_classes: set[str] = field(default_factory=lambda: {"public", "internal"})
    input_cost_per_mtok: float = 0.0
    output_cost_per_mtok: float = 0.0
    max_output_tokens: int = 4096
    # what this model needs in the request beyond the adapter's own fields, e.g. a reasoning effort
    request_fields: dict[str, Any] = field(default_factory=dict)


class ModelRouter:
    """Picks a model for a role, enforcing the provider allowlist and data residency, with retry and fallback."""

    def __init__(
        self,
        adapters: dict[str, ModelAdapter],
        profiles: list[ModelProfile],
        roles: dict[str, list[str]],
        allowed_providers: set[str],
        max_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.adapters = adapters
        self.profiles = {p.name: p for p in profiles}
        self.roles = roles
        self.allowed_providers = allowed_providers
        self.max_retries = max_retries
        self._sleep = sleep
        self.clock = clock
        for role, names in roles.items():
            for n in names:
                if n not in self.profiles:
                    raise ValueError(f"role {role!r} names unknown model profile {n!r}")
                if self.profiles[n].provider not in adapters:
                    raise ValueError(f"model {n!r} uses provider {self.profiles[n].provider!r} which has no adapter")

    def may_receive(self, role: str, data_classes: set[str]) -> bool:
        """Whether some model of this role that can use tools and be called now is allowed all of these data classes."""
        profiles = [self.profiles[name] for name in self.roles.get(role, [])]
        return any(
            p.provider in self.allowed_providers
            and data_classes <= p.data_classes
            and p.supports_tools
            and self.adapters[p.provider].available()
            for p in profiles
        )

    def candidates(
        self, role: str, data_classes: set[str], needs_tools: bool = True, request_tokens: int = 0
    ) -> list[ModelProfile]:
        """The approved profiles for a role, in order, that may take this request.

        A profile is skipped when its provider is not allowed or not configured, it may not receive one of the data
        classes, the request needs tools it does not support, or the request will not fit its context window.
        """
        if role not in self.roles:
            raise PolicyError(f"no models configured for role {role!r}")
        out: list[ModelProfile] = []
        too_small: list[str] = []
        for name in self.roles[role]:
            p = self.profiles[name]
            if p.provider not in self.allowed_providers:
                continue
            if not data_classes <= p.data_classes:
                continue
            if needs_tools and not p.supports_tools:
                continue
            if not self.adapters[p.provider].available():
                continue
            if request_tokens + min(p.max_output_tokens, OUTPUT_RESERVE) > p.context_tokens:
                too_small.append(f"{p.name} ({p.context_tokens} tokens)")
                continue
            out.append(p)
        if not out:
            if too_small:
                raise PolicyError(
                    f"the request (about {request_tokens} tokens) does not fit the context window of any approved "
                    f"model for role {role!r}: " + ", ".join(too_small)
                )
            raise PolicyError(
                f"no approved, configured model for role {role!r} may receive data classes {sorted(data_classes)}"
            )
        return out

    def complete(
        self,
        role: str,
        messages: list[Message],
        tools: list[ToolSpec],
        data_classes: set[str],
        max_tokens: int | None = None,
        deadline: float | None = None,
        classes_now: Callable[[], set[str]] | None = None,
    ) -> tuple[ModelResponse, ModelProfile]:
        """Call the first approved model that answers, retrying and falling back on provider failures.

        deadline is a time on the router's clock. No call starts after it, each call's timeout is cut to the time
        left, and no back-off sleeps past it: a turn's time budget holds inside a single model call.

        classes_now, when given, is asked before every retry and fallback: a file can become more restricted while an
        earlier attempt is running, and the text then goes to no model that is not allowed its new class.
        """
        failures: list[dict[str, Any]] = []
        candidates = self.candidates(
            role, data_classes, needs_tools=bool(tools), request_tokens=estimate_tokens(messages, tools)
        )
        for n, profile in enumerate(candidates):
            adapter = self.adapters[profile.provider]
            for attempt in range(self.max_retries + 1):
                if failures and classes_now is not None and not classes_now() <= profile.data_classes:
                    failures.append(
                        {
                            "provider": profile.provider,
                            "model": profile.name,
                            "kind": "policy",
                            "status": None,
                            "reason": "a file behind the request now has a data class this model may not receive",
                        }
                    )
                    break
                remaining = None if deadline is None else deadline - self.clock()
                if remaining is not None and remaining <= 0:
                    failures.append(
                        {
                            "provider": profile.provider,
                            "model": profile.name,
                            "kind": "deadline",
                            "status": None,
                            "reason": "the turn's time budget ran out",
                        }
                    )
                    raise ProviderError(
                        "deadline", "the turn's time budget ran out before a model answered", failures=failures
                    )
                try:
                    limit = min(max_tokens or profile.max_output_tokens, profile.max_output_tokens)
                    options: dict[str, Any] = {}
                    if remaining is not None:
                        options["timeout"] = remaining
                    if profile.request_fields:
                        options["request_fields"] = profile.request_fields
                    resp = adapter.complete(profile.model, messages, tools, max_tokens=limit, **options)
                    # the calls' arguments stay as they came, so that a tool can refuse them (Session.run_tool)
                    resp.text, resp.replay = whole_text(resp.text), whole_text(resp.replay)
                    resp.provider_blocks = whole_text(resp.provider_blocks)
                    resp.tool_calls = [
                        replace(c, id=whole_text(c.id), name=whole_text(c.name)) for c in resp.tool_calls
                    ]
                    resp.usage.cost = (
                        resp.usage.input_tokens * profile.input_cost_per_mtok
                        + resp.usage.output_tokens * profile.output_cost_per_mtok
                    ) / 1_000_000
                    return resp, profile
                except ProviderError as exc:
                    wait = min(exc.retry_after if exc.retry_after is not None else 2**attempt, MAX_BACKOFF_SECONDS)
                    left = None if deadline is None else deadline - self.clock()
                    retry = exc.retryable and attempt < self.max_retries and (left is None or wait < left)
                    record = {
                        "provider": profile.provider,
                        "model": profile.name,
                        "kind": exc.kind,
                        "status": exc.status,
                        "reason": redact(exc.message, self._secrets(adapter))[:REASON_CHARS],
                    }
                    failures.append(record)
                    if retry:
                        then = "retry"
                    elif n + 1 < len(candidates):
                        then = f"fall back to {candidates[n + 1].name}"
                    else:
                        then = "give up"
                    log.warning(
                        "provider call failed",
                        extra={
                            **record,
                            "role": role,
                            "attempt": attempt + 1,
                            "next": then,
                            "backoff": wait if retry else 0,
                        },
                    )
                    if not retry:
                        break
                    self._sleep(wait)
        summary = "; ".join(
            f"{f['model']} ({f['provider']}): {f['kind']}" + (f" {f['status']}" if f["status"] else "")
            for f in failures
        )
        log.error("every approved model failed", extra={"role": role, "failures": failures})
        raise ProviderError("server", "all approved models failed: " + summary, failures=failures)

    @staticmethod
    def _secrets(adapter: ModelAdapter) -> list[str]:
        """The adapter's own API key value (when set), so an error that echoes it never reaches a log or a reply."""
        env = getattr(getattr(adapter, "config", None), "api_key_env", None)
        return [os.environ.get(env, "")] if env else []
