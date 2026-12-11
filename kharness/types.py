"""Provider-neutral message and tool types shared by every adapter."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema of the arguments


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Message:
    role: str  # "system" | "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None  # for role == "tool"
    tool_name: str | None = None  # for role == "tool"


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    cost: float = 0.0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.seconds += other.seconds
        self.cost += other.cost

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class ModelResponse:
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    model: str
    provider: str
    stop_reason: str = ""


DATA_CLASSES = ("public", "internal", "confidential", "restricted")


def check_data_class(value: str) -> str:
    """Return the data class if it is one of DATA_CLASSES, else raise ValueError naming the allowed ones."""
    if value not in DATA_CLASSES:
        raise ValueError(f"unknown data class {value!r}; expected one of {', '.join(DATA_CLASSES)}")
    return value


class ProviderError(Exception):
    """A provider failure in the standard form every adapter raises."""

    def __init__(
        self,
        kind: str,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
        failures: list[dict[str, Any]] | None = None,
    ):
        super().__init__(f"{kind}: {message}")
        # "rate_limit" | "timeout" | "server" | "auth" | "bad_request" | "network" | "bad_response"
        self.kind = kind
        self.message = message
        self.status = status
        self.retry_after = retry_after
        # when every model failed: one record per failed attempt (provider, model, kind, status, reason), no secrets
        self.failures = failures or []

    @property
    def retryable(self) -> bool:
        return self.kind in {"rate_limit", "timeout", "server", "network"}


class PolicyError(Exception):
    """Raised when a request would break an enterprise policy (residency, permissions, scope)."""
