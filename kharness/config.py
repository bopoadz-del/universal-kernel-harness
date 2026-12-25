"""The deployment config schema. Every config is validated in full before anything boots; a bad config fails loudly."""

from __future__ import annotations

import ipaddress
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .types import DATA_CLASSES, check_data_class

Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]
EnvVar = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MIN_DEVICE_KEY_CHARS = 32
ROLES = ("orchestrator", "worker")
# request fields that carry the conversation, the tools or the reply's form: a model profile may not replace them
HARNESS_FIELDS = frozenset(
    {
        "model",
        "messages",
        "contents",
        "system",
        "systemInstruction",
        "system_instruction",
        "cachedContent",
        "cached_content",
        "tools",
        "tool_choice",
        "toolConfig",
        "tool_config",
        "functions",
        "function_call",
        "stream",
    }
)


class ConfigError(ValueError):
    """The config file is missing, unreadable or breaks the schema."""


def check_data_classes(v: list[str]) -> list[str]:
    bad = [c for c in v if c not in DATA_CLASSES]
    if bad:
        raise ValueError(f"unknown data classes {bad}; expected some of {list(DATA_CLASSES)}")
    if len(set(v)) != len(v):
        raise ValueError("data_classes lists a class twice")
    return v


class _Strict(BaseModel):
    # strict: no coercion, so `true` is not accepted where an integer is required, nor "5" for 5
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


def is_loopback_host(host: str) -> bool:
    """True for a host that never leaves this machine: localhost (and *.localhost) or a loopback IP literal."""
    host = host.strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ProviderSpec(_Strict):
    name: Name
    kind: Literal["openai_compat", "anthropic", "gemini"]
    base_url: Annotated[str, Field(pattern=r"^https?://[^\s/]+")]
    api_key_env: EnvVar | None = None
    timeout: Annotated[float, Field(gt=0, le=600)] = 120.0
    extra_headers: dict[str, str] = Field(default_factory=dict)
    reasoning_field: Literal["reasoning_content", "reasoning", "reasoning_details"] | None = None

    @model_validator(mode="after")
    def _reasoning_field_is_openai_format(self) -> ProviderSpec:
        if self.reasoning_field and self.kind != "openai_compat":
            raise ValueError(f"provider {self.name}: reasoning_field is only for kind openai_compat")
        return self

    @model_validator(mode="after")
    def _no_key_over_plain_http(self) -> ProviderSpec:
        # a key (or any header that may carry one) sent over plain HTTP to another machine travels in clear text
        url = urlsplit(self.base_url)
        sends_secrets = self.api_key_env is not None or bool(self.extra_headers)
        if url.scheme == "http" and sends_secrets and not is_loopback_host(url.hostname or ""):
            raise ValueError(
                f"provider {self.name}: base_url {self.base_url} is plain http to a remote host, so its key would be "
                "sent in clear text; use https, or http only to a loopback host (localhost, 127.0.0.1, ::1)"
            )
        return self


class ModelSpec(_Strict):
    name: Name
    provider: Name
    model: Annotated[str, Field(min_length=1)]
    context_tokens: Annotated[int, Field(gt=0)] = 128_000
    supports_tools: bool = True
    data_classes: list[str] = Field(default_factory=lambda: ["public", "internal"], min_length=1)
    input_cost_per_mtok: Annotated[float, Field(ge=0)] = 0.0
    output_cost_per_mtok: Annotated[float, Field(ge=0)] = 0.0
    max_output_tokens: Annotated[int, Field(gt=0, le=1_000_000)] = 4096
    request_fields: dict[str, Any] = Field(default_factory=dict)

    @field_validator("data_classes")
    @classmethod
    def _classes(cls, v: list[str]) -> list[str]:
        return check_data_classes(v)

    @field_validator("request_fields")
    @classmethod
    def _fields(cls, v: dict[str, Any]) -> dict[str, Any]:
        owned = sorted(set(v) & HARNESS_FIELDS)
        if owned:
            raise ValueError(f"request_fields may not set {owned}: the harness writes those itself")
        return v


def parse_expiry(value: str) -> datetime:
    """An ISO 8601 date-time with a UTC offset (``2027-01-31T00:00:00+00:00``); a naive time is refused."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{value!r} is not an ISO 8601 date-time") from None
    if when.tzinfo is None:
        raise ValueError(f"{value!r} has no UTC offset; write it as e.g. 2027-01-31T00:00:00+00:00")
    return when


class TokenSpec(_Strict):
    """One more token a user may sign in with (to rotate: add the new token here, then drop the old one)."""

    sha256: str
    expires: str | None = None

    @field_validator("sha256")
    @classmethod
    def _hash(cls, v: str) -> str:
        if not HEX64.match(v.strip().lower()):
            raise ValueError("sha256 must be a sha256 hex hash (run `kharness token`)")
        return v.strip().lower()

    @field_validator("expires")
    @classmethod
    def _expires(cls, v: str | None) -> str | None:
        if v is not None:
            parse_expiry(v)
        return v


class UserSpec(_Strict):
    id: Name
    name: str | None = None
    groups: list[Name] = Field(default_factory=list)
    admin: bool = False
    token_sha256: str | None = None
    token_sha256_env: EnvVar | None = None
    device_key_env: EnvVar | None = None  # holds the key of this user's own device, for consent "device"
    token_expires: str | None = None  # the main token stops working at this time (ISO 8601 with offset)
    tokens: list[TokenSpec] = Field(default_factory=list)  # further tokens, each with its own expiry

    @model_validator(mode="after")
    def _one_token_source(self) -> UserSpec:
        if (self.token_sha256 is None) == (self.token_sha256_env is None):
            raise ValueError(f"user {self.id}: give exactly one of token_sha256 or token_sha256_env")
        if self.token_sha256 is not None and not HEX64.match(self.token_sha256.strip().lower()):
            raise ValueError(f"user {self.id}: token_sha256 must be a sha256 hex hash (run `kharness token`)")
        if self.token_expires is not None:
            try:
                parse_expiry(self.token_expires)
            except ValueError as exc:
                raise ValueError(f"user {self.id}: token_expires: {exc}") from None
        return self


class BudgetSpec(_Strict):
    max_rounds: Annotated[int, Field(ge=1, le=200)] = 12
    max_tokens: Annotated[int, Field(ge=1000)] = 200_000
    max_seconds: Annotated[float, Field(gt=0, le=3600)] = 300.0
    worker_rounds: Annotated[int, Field(ge=1, le=100)] = 6
    max_workers: Annotated[int, Field(ge=1, le=32)] = 4
    correction_rounds: Annotated[int, Field(ge=0, le=5)] = 1


class LimitsSpec(_Strict):
    max_question_chars: Annotated[int, Field(ge=1, le=200_000)] = 4000
    rate_limit_per_minute: Annotated[int, Field(ge=1, le=10_000)] = 30
    max_upload_bytes: Annotated[int, Field(ge=1, le=1024 * 1024 * 1024)] = 50 * 1024 * 1024
    max_history_turns: Annotated[int, Field(ge=1, le=200)] = 5
    max_conversations_per_user: Annotated[int, Field(ge=1, le=10_000)] = 50
    conversation_ttl_seconds: Annotated[float, Field(gt=0, le=365 * 86_400)] = 30 * 86_400.0
    max_saved_turns: Annotated[int, Field(ge=1, le=2000)] = 200
    notebook_max_records: Annotated[int, Field(ge=1, le=10_000)] = 200
    notebook_max_bytes: Annotated[int, Field(ge=1, le=16 * 1024 * 1024)] = 32 * 1024
    max_cells: Annotated[int, Field(ge=1, le=100_000_000)] = 2_000_000
    max_pdf_pages: Annotated[int, Field(ge=1, le=100_000)] = 2_000
    max_unzipped_bytes: Annotated[int, Field(ge=1, le=16 * 1024**3)] = 512 * 1024 * 1024
    memory_max_items: Annotated[int, Field(ge=1, le=10_000)] = 100  # kept for one chat
    memory_max_chars: Annotated[int, Field(ge=1, le=4_000_000)] = 32 * 1024
    max_open_actions: Annotated[int, Field(ge=1, le=10_000)] = 50  # waiting or scheduled, for one user
    approval_ttl_seconds: Annotated[float, Field(gt=0, le=30 * 86_400)] = 86_400.0
    actions_kept_seconds: Annotated[float, Field(ge=3600, le=3650 * 86_400)] = 90 * 86_400.0
    messages_kept: Annotated[int, Field(ge=1, le=100_000)] = 500  # received messages, for one user
    calc_time_limit_seconds: Annotated[float, Field(gt=0, le=600)] = 5.0  # one call of a checked calculator
    calc_memory_mb: Annotated[int, Field(ge=64, le=65_536)] = 512  # the memory its process may use


class DestinationSpec(_Strict):
    """Somebody messages may be sent to. Nobody else can be reached."""

    name: Annotated[str, Field(min_length=1, max_length=64)]
    address: Annotated[str, Field(min_length=1, max_length=256)]
    groups: list[Name] = Field(default_factory=list)  # who may send there; empty: every user


class SenderSpec(_Strict):
    """The user a received message belongs to, by the address it came from."""

    address: Annotated[str, Field(min_length=1, max_length=256)]
    user: Name


class _Outward(_Strict):
    """A service the harness acts on: one of kharness/providers, by name, with that service's own settings."""

    provider: Name
    settings: dict[str, Any]
    data_classes: list[str] = Field(default_factory=lambda: ["public", "internal"], min_length=1)

    @field_validator("data_classes")
    @classmethod
    def _classes(cls, v: list[str]) -> list[str]:
        return check_data_classes(v)


class MessagingSpec(_Outward):
    destinations: list[DestinationSpec] = Field(default_factory=list)
    senders: list[SenderSpec] = Field(default_factory=list)
    consent: Literal["none", "user", "device"] = "user"
    inbound_data_class: str = "internal"

    @field_validator("inbound_data_class")
    @classmethod
    def _inbound(cls, v: str) -> str:
        return check_data_class(v)


class ColumnSpec(_Strict):
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\[\]\s](?:[^\[\]\n\r\t]*[^\[\]\s])?$")]
    type: Literal["text", "number", "date", "boolean"]


class SheetSpec(_Strict):
    name: Name
    target: Annotated[str, Field(min_length=1, max_length=256)]  # in the provider's own terms
    columns: list[ColumnSpec] = Field(min_length=1, max_length=200)  # every column from the first, in order
    groups: list[Name] = Field(default_factory=list)  # who may read and write it; empty: every user
    data_class: str = "internal"

    @field_validator("data_class")
    @classmethod
    def _class(cls, v: str) -> str:
        return check_data_class(v)

    @model_validator(mode="after")
    def _columns_once(self) -> SheetSpec:
        if len({c.name for c in self.columns}) != len(self.columns):
            raise ValueError(f"sheet {self.name}: a column name appears twice")
        return self


class SpreadsheetSpec(_Outward):
    sheets: list[SheetSpec] = Field(min_length=1)
    consent: Literal["user", "device"] = "user"  # a change is always shown before it is written

    @model_validator(mode="after")
    def _sheets_once(self) -> SpreadsheetSpec:
        if len({s.name for s in self.sheets}) != len(self.sheets):
            raise ValueError("spreadsheet: a sheet name appears twice")
        held = sorted({s.data_class for s in self.sheets} - set(self.data_classes))
        if held:
            raise ValueError(f"spreadsheet: data_classes lacks {held}, which its own sheets hold")
        return self


class ScheduleSpec(_Strict):
    poll_seconds: Annotated[float, Field(gt=0, le=3600)] = 5.0
    max_attempts: Annotated[int, Field(ge=1, le=20)] = 3  # tries at looking before a step; a step runs once
    retry_seconds: Annotated[float, Field(gt=0, le=86_400)] = 60.0
    max_late_seconds: Annotated[float, Field(ge=60, le=30 * 86_400)] = 86_400.0


class VisionSpec(_Strict):
    """The vision model that reads drawing zones: a named, declared provider, never one picked in code."""

    provider: Name
    base_url: Annotated[str, Field(pattern=r"^https?://[^\s/]+")]
    api_key_env: EnvVar
    model: Annotated[str, Field(min_length=1)]
    fallback_models: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)
    # data classes a drawing may hold and still be sent to this provider (the same residency rule as models)
    data_classes: list[str] = Field(default_factory=lambda: ["public", "internal"], min_length=1)
    render_scale: Annotated[float, Field(gt=0, le=16)] = 4.0
    timeout_s: Annotated[float, Field(gt=0, le=600)] = 120.0
    max_zone_pixels: Annotated[int, Field(gt=0, le=200_000_000)] = 16_000_000
    max_output_tokens: Annotated[int, Field(gt=0, le=1_000_000)] = 4096
    # declared unit normalisation: a read number is confirmed when it equals a text-layer number times one of
    # these factors either way (1 and 1000 cover the same length written in metres and in millimetres)
    unit_scales: list[Annotated[int, Field(ge=1)]] = Field(default_factory=lambda: [1, 1000], min_length=1)

    @field_validator("data_classes")
    @classmethod
    def _classes(cls, v: list[str]) -> list[str]:
        return check_data_classes(v)

    @model_validator(mode="after")
    def _models(self) -> VisionSpec:
        names = [self.model, *self.fallback_models]
        if len(set(names)) != len(names):
            raise ValueError("vision: model and fallback_models must name each model once")
        if 1 not in self.unit_scales:
            raise ValueError("vision: unit_scales must include 1 (the number as written)")
        return self

    @model_validator(mode="after")
    def _no_key_over_plain_http(self) -> VisionSpec:
        # the vision call always carries the key named by api_key_env, so plain http may only reach this machine
        url = urlsplit(self.base_url)
        if url.scheme == "http" and not is_loopback_host(url.hostname or ""):
            raise ValueError(
                f"vision: base_url {self.base_url} is plain http to a remote host, so its key would be sent in clear "
                "text; use https, or http only to a loopback host (localhost, 127.0.0.1, ::1)"
            )
        return self


class HarnessConfig(_Strict):
    enterprise_name: Annotated[str, Field(min_length=1)]
    scope: Annotated[str, Field(min_length=1)]
    data_dir: Annotated[str, Field(min_length=1)]
    state_dir: str | None = None
    providers: list[ProviderSpec] = Field(min_length=1)
    allowed_providers: list[Name] = Field(min_length=1)
    models: list[ModelSpec] = Field(min_length=1)
    roles: dict[str, list[Name]]
    users: list[UserSpec] = Field(min_length=1)
    allow_missing_permissions: bool = False
    allow_state_reset: bool = False  # see Settings.allow_state_reset: off, a corrupt state file stops boot
    budgets: BudgetSpec = Field(default_factory=BudgetSpec)
    limits: LimitsSpec = Field(default_factory=LimitsSpec)
    vision: VisionSpec | None = None
    messaging: MessagingSpec | None = None
    spreadsheet: SpreadsheetSpec | None = None
    schedule: ScheduleSpec = Field(default_factory=ScheduleSpec)

    @field_validator("enterprise_name", "scope", "data_dir")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty or only whitespace")
        return v

    @field_validator("state_dir")
    @classmethod
    def _state_not_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("must not be empty or only whitespace (leave it out for the default)")
        return v

    @model_validator(mode="after")
    def _references(self) -> HarnessConfig:
        problems: list[str] = []
        if self.state_dir is not None and path_within(self.state_dir, self.data_dir):
            problems.append(
                f"state_dir {self.state_dir!r} is inside data_dir {self.data_dir!r}; data_dir is read-only, "
                "so the state directory must be outside it"
            )

        def dupes(kind: str, names: list[str]) -> None:
            seen: set[str] = set()
            for n in names:
                if n in seen:
                    problems.append(f"duplicate {kind} name {n!r}")
                seen.add(n)

        dupes("provider", [p.name for p in self.providers])
        dupes("model", [m.name for m in self.models])
        dupes("user", [u.id for u in self.users])
        dupes("allowed provider", list(self.allowed_providers))
        providers = {p.name for p in self.providers} | ({self.vision.provider} if self.vision else set())
        models = {m.name: m for m in self.models}
        if self.vision and self.vision.provider not in self.allowed_providers:
            problems.append(f"vision provider {self.vision.provider!r} is not in allowed_providers")
        allowed = set(self.allowed_providers)
        for name in self.allowed_providers:
            if name not in providers:
                problems.append(f"allowed_providers names unknown provider {name!r}")
        for m in self.models:
            if m.provider not in providers:
                problems.append(f"model {m.name!r} uses unknown provider {m.provider!r}")
        for role in self.roles:
            if role not in ROLES:
                problems.append(f"unknown role {role!r}; roles are {list(ROLES)}")
        for role in ROLES:
            names = self.roles.get(role)
            if not names:
                problems.append(f"role {role!r} must list at least one model")
                continue
            dupes(f"{role} role model", names)
            unknown = [n for n in names if n not in models]
            if unknown:
                problems.append(f"role {role!r} names unknown models {unknown}")
            elif not any(models[n].provider in allowed for n in names):
                problems.append(f"role {role!r} has no model whose provider is in allowed_providers")
        outward = [o for o in (self.messaging, self.spreadsheet) if o is not None]
        if any(o.consent == "device" for o in outward) and not any(u.device_key_env for u in self.users):
            problems.append('consent "device" needs a user with device_key_env, or nobody could ever approve')
        if not any(u.admin for u in self.users):
            problems.append("at least one user must be an admin")
        if problems:
            raise ValueError("; ".join(problems))
        return self


def path_within(inner: str | Path, outer: str | Path) -> bool:
    """True when `inner` is `outer` or below it, read lexically (relative paths share one base; no file access).

    Two paths of which one is absolute and the other relative cannot be compared lexically: False here, and
    resolve_dirs compares the resolved paths.
    """
    a, b = str(inner), str(outer)
    if os.path.isabs(a) != os.path.isabs(b):
        return False
    a, b = os.path.normpath(a), os.path.normpath(b)
    return a == b or b == "." or a.startswith(b.rstrip(os.sep) + os.sep)


def ensure_outside(state_dir: Path, data_dir: Path) -> None:
    """Refuse a state directory that is the read-only data directory or lies inside it (symlinks resolved)."""
    s, d = Path(state_dir).resolve(), Path(data_dir).resolve()
    if s == d or d in s.parents:
        raise ConfigError(
            f"state directory {s} is inside the read-only data_dir {d}; the harness never writes into data_dir "
            "(set state_dir or KHARNESS_STATE_DIR to a directory outside it)"
        )


def parse_config(data: object) -> HarnessConfig:
    try:
        return HarnessConfig.model_validate(data)
    except ValidationError as exc:
        lines = []
        for err in exc.errors():
            where = ".".join(str(x) for x in err["loc"]) or "config"
            lines.append(f"{where}: {err['msg']}")
        raise ConfigError("invalid config:\n  " + "\n  ".join(lines)) from None


def read_config(path: Path) -> HarnessConfig:
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"config file {path} does not exist") from None
    except ValueError as exc:
        raise ConfigError(f"config file {path} is not valid JSON: {exc}") from None
    return parse_config(data)


def resolve_dirs(cfg: HarnessConfig, config_path: Path) -> tuple[Path, Path]:
    """The data dir (shipped, read-only) and the state dir (runtime writes), both absolute."""
    base = Path(config_path).resolve().parent
    data_dir = Path(cfg.data_dir)
    if not data_dir.is_absolute():
        data_dir = base / data_dir
    if not data_dir.is_dir():
        raise ConfigError(f"data_dir {data_dir} does not exist")
    env_state = os.environ.get("KHARNESS_STATE_DIR", "").strip()
    if env_state:
        state_dir = Path(env_state)
    elif cfg.state_dir:
        state_dir = Path(cfg.state_dir)
        if not state_dir.is_absolute():
            state_dir = base / state_dir
    else:
        state_dir = default_state_dir(cfg.enterprise_name)
    ensure_outside(state_dir, data_dir)
    return data_dir.resolve(), state_dir.resolve()


def default_state_dir(enterprise_name: str) -> Path:
    """Outside the source tree: $XDG_STATE_HOME/kharness/<enterprise> (default ~/.local/state/kharness/<enterprise>)."""
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    slug = re.sub(r"[^a-z0-9]+", "-", enterprise_name.lower()).strip("-") or "default"
    return Path(root) / "kharness" / slug


def resolve_token_hash(u: UserSpec) -> str:
    """A user's token hash, written in the config or read from the env var the config names."""
    if u.token_sha256_env:
        value = os.environ.get(u.token_sha256_env, "").strip().lower()
        if not HEX64.match(value):
            raise ConfigError(f"user {u.id}: env var {u.token_sha256_env} must hold a sha256 hex token hash")
        return value
    return (u.token_sha256 or "").strip().lower()


def check_device_key(u: UserSpec) -> None:
    """A device key named in the config must be set, and long enough that nobody can guess it."""
    if u.device_key_env and len(os.environ.get(u.device_key_env, "")) < MIN_DEVICE_KEY_CHARS:
        raise ConfigError(
            f"user {u.id}: env var {u.device_key_env} must hold a device key of at least {MIN_DEVICE_KEY_CHARS} "
            "characters (run `kharness token` for one)"
        )


def orchestrator_ready(cfg: HarnessConfig) -> list[str]:
    """Names of orchestrator models that could answer now: allowed provider, and keyless or key set."""
    providers = {p.name: p for p in cfg.providers}
    models = {m.name: m for m in cfg.models}
    out = []
    for name in cfg.roles.get("orchestrator", []):
        m = models[name]
        p = providers[m.provider]
        if (
            p.name in cfg.allowed_providers
            and m.supports_tools
            and (not p.api_key_env or os.environ.get(p.api_key_env))
        ):
            out.append(name)
    return out
