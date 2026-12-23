"""Provider-neutral message and tool types shared by every adapter."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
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
    # An assistant turn exactly as the provider returned it (thinking blocks, signatures and all), with the adapter
    # kind that produced it. The same kind of adapter replays it unchanged; any other kind uses content/tool_calls.
    provider_blocks: list[dict[str, Any]] | None = None
    provider_kind: str | None = None
    # Fields the named provider wants back with this turn whenever it is replayed (its reasoning text): sent only to
    # that provider, never shown to a user and never sent to another one.
    provider: str | None = None
    replay: dict[str, Any] | None = None


FINISH_COMPLETE = "complete"
FINISH_TRUNCATED = "truncated"  # the reply hit the output-token limit; its text or tool calls may be cut short
FINISH_REFUSED = "refused"  # the provider declined or filtered the reply
FINISHES = (FINISH_COMPLETE, FINISH_TRUNCATED, FINISH_REFUSED)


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
    stop_reason: str = ""  # the provider's own word for why it stopped
    finish: str = FINISH_COMPLETE  # that word mapped onto FINISHES by the adapter
    provider_blocks: list[dict[str, Any]] | None = None
    provider_kind: str | None = None
    replay: dict[str, Any] | None = None  # see Message.replay

    def as_text(self) -> Message:
        """The assistant turn without its tool calls: what is kept of a reply that was cut off."""
        return Message("assistant", self.text, provider=self.provider, replay=self.replay)

    def as_message(self) -> Message:
        """The assistant turn to put back into the conversation, keeping the provider's own blocks for replay."""
        return Message(
            "assistant",
            self.text,
            [replace(c, arguments=whole_text(c.arguments)) for c in self.tool_calls],
            provider_blocks=self.provider_blocks,
            provider_kind=self.provider_kind,
            provider=self.provider,
            replay=self.replay,
        )


def whole_text(value: Any) -> Any:
    """The value with every half of a character in its texts (a lone surrogate, which JSON can carry and UTF-8 cannot)
    replaced by "?": nothing that holds one can be sent, written or shown."""
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, dict):
        return {whole_text(k): whole_text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [whole_text(v) for v in value]
    return value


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
        # "rate_limit" | "timeout" | "server" | "auth" | "bad_request" | "network" | "bad_response" | "deadline"
        self.kind = kind
        self.message = message
        self.status = status
        self.retry_after = retry_after
        # when every model failed: one record per failed attempt (provider, model, kind, status, reason), no secrets
        self.failures = failures or []

    @property
    def retryable(self) -> bool:
        return self.kind in {"rate_limit", "timeout", "server", "network"}


class NotAllowedError(Exception):
    """This user may see the thing but not change it."""


class PolicyError(Exception):
    """Raised when a request would break an enterprise policy (residency, permissions, scope)."""
