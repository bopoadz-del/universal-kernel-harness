"""Model profiles and routing.

Which model serves which role, under the enterprise's allowlist and data residency rules.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .adapters.base import ModelAdapter
from .types import Message, ModelResponse, PolicyError, ProviderError, ToolSpec

log = logging.getLogger("kharness.router")
REASON_CHARS = 200
_BEARER = re.compile(r"(?i)(bearer\s+|api[_-]?key[\"'=:\s]+|x-goog-api-key[\"'=:\s]+)[A-Za-z0-9._\-]{8,}")


def redact(text: str, secrets: list[str]) -> str:
    """Remove every known secret value and anything shaped like a bearer token or API key from `text`."""
    for value in secrets:
        if value and len(value) >= 4:
            text = text.replace(value, "[redacted]")
    return _BEARER.sub(lambda m: m.group(1) + "[redacted]", text)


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
    ) -> None:
        self.adapters = adapters
        self.profiles = {p.name: p for p in profiles}
        self.roles = roles
        self.allowed_providers = allowed_providers
        self.max_retries = max_retries
        self._sleep = sleep
        for role, names in roles.items():
            for n in names:
                if n not in self.profiles:
                    raise ValueError(f"role {role!r} names unknown model profile {n!r}")
                if self.profiles[n].provider not in adapters:
                    raise ValueError(f"model {n!r} uses provider {self.profiles[n].provider!r} which has no adapter")

    def candidates(self, role: str, data_classes: set[str]) -> list[ModelProfile]:
        if role not in self.roles:
            raise PolicyError(f"no models configured for role {role!r}")
        out = []
        for name in self.roles[role]:
            p = self.profiles[name]
            if p.provider not in self.allowed_providers:
                continue
            if not data_classes <= p.data_classes:
                continue
            if not p.supports_tools:
                continue
            if not self.adapters[p.provider].available():
                continue
            out.append(p)
        if not out:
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
    ) -> tuple[ModelResponse, ModelProfile]:
        failures: list[dict[str, Any]] = []
        candidates = self.candidates(role, data_classes)
        for n, profile in enumerate(candidates):
            adapter = self.adapters[profile.provider]
            for attempt in range(self.max_retries + 1):
                try:
                    resp = adapter.complete(
                        profile.model,
                        messages,
                        tools,
                        max_tokens=min(max_tokens or profile.max_output_tokens, profile.max_output_tokens),
                    )
                    resp.usage.cost = (
                        resp.usage.input_tokens * profile.input_cost_per_mtok
                        + resp.usage.output_tokens * profile.output_cost_per_mtok
                    ) / 1_000_000
                    return resp, profile
                except ProviderError as exc:
                    retry = exc.retryable and attempt < self.max_retries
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
                        extra={**record, "role": role, "attempt": attempt + 1, "next": then},
                    )
                    if not retry:
                        break
                    self._sleep(exc.retry_after if exc.retry_after is not None else min(2**attempt, 30))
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
