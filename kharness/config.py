"""The deployment config schema. Every config is validated in full before anything boots; a bad config fails loudly."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .types import DATA_CLASSES

Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]
EnvVar = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ROLES = ("orchestrator", "worker")


class ConfigError(ValueError):
    """The config file is missing, unreadable or breaks the schema."""


class _Strict(BaseModel):
    # strict: no coercion, so `true` is not accepted where an integer is required, nor "5" for 5
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ProviderSpec(_Strict):
    name: Name
    kind: Literal["openai_compat", "anthropic", "gemini"]
    base_url: Annotated[str, Field(pattern=r"^https?://[^\s/]+")]
    api_key_env: EnvVar | None = None
    timeout: Annotated[float, Field(gt=0, le=600)] = 120.0
    extra_headers: dict[str, str] = Field(default_factory=dict)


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

    @field_validator("data_classes")
    @classmethod
    def _classes(cls, v: list[str]) -> list[str]:
        bad = [c for c in v if c not in DATA_CLASSES]
        if bad:
            raise ValueError(f"unknown data classes {bad}; expected some of {list(DATA_CLASSES)}")
        if len(set(v)) != len(v):
            raise ValueError("data_classes lists a class twice")
        return v


class UserSpec(_Strict):
    id: Name
    name: str | None = None
    groups: list[Name] = Field(default_factory=list)
    admin: bool = False
    token_sha256: str | None = None
    token_sha256_env: EnvVar | None = None

    @model_validator(mode="after")
    def _one_token_source(self) -> UserSpec:
        if (self.token_sha256 is None) == (self.token_sha256_env is None):
            raise ValueError(f"user {self.id}: give exactly one of token_sha256 or token_sha256_env")
        if self.token_sha256 is not None and not HEX64.match(self.token_sha256.strip().lower()):
            raise ValueError(f"user {self.id}: token_sha256 must be a sha256 hex hash (run `kharness token`)")
        return self


class BudgetSpec(_Strict):
    max_rounds: Annotated[int, Field(ge=1, le=200)] = 12
    max_tokens: Annotated[int, Field(ge=1000)] = 200_000
    max_seconds: Annotated[float, Field(gt=0, le=3600)] = 300.0
    worker_rounds: Annotated[int, Field(ge=1, le=100)] = 6
    max_workers: Annotated[int, Field(ge=1, le=32)] = 4


class LimitsSpec(_Strict):
    max_question_chars: Annotated[int, Field(ge=1, le=200_000)] = 4000
    rate_limit_per_minute: Annotated[int, Field(ge=1, le=10_000)] = 30
    max_upload_bytes: Annotated[int, Field(ge=1, le=1024 * 1024 * 1024)] = 50 * 1024 * 1024
    max_history_turns: Annotated[int, Field(ge=1, le=200)] = 5
    max_conversations_per_user: Annotated[int, Field(ge=1, le=10_000)] = 50
    conversation_ttl_seconds: Annotated[float, Field(gt=0, le=30 * 86_400)] = 86_400.0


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
    budgets: BudgetSpec = Field(default_factory=BudgetSpec)
    limits: LimitsSpec = Field(default_factory=LimitsSpec)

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
        providers = {p.name for p in self.providers}
        models = {m.name: m for m in self.models}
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
