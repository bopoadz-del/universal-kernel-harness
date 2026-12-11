"""The harness container: loads an enterprise deployment from config and wires every component together.

Shipped data (``data_dir``: files, permissions, seed formulas and kernels) is only ever read. Everything written at
run time (uploads, upload permissions, approved formulas and kernels, the audit log) goes to ``state_dir``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .adapters.base import ModelAdapter, ProviderConfig, build_adapter
from .audit import AuditLog
from .catalogue import Catalogue, CatalogueEntry, FileAccess, PermissionsManifest
from .config import HarnessConfig, read_config, resolve_dirs, resolve_token_hash
from .formulas import ENTERPRISE, Formula, FormulaError, FormulaRegistry
from .kernels import Kernel, KernelError, KernelStore
from .orchestrator import Budgets, Session, TurnResult, new_draft_id, rules_version
from .router import ModelProfile, ModelRouter
from .state import read_state, write_state
from .types import Message, PolicyError, check_data_class

log = logging.getLogger("kharness")


@dataclass
class User:
    id: str
    name: str
    groups: set[str]
    token_sha256: str
    admin: bool = False


@dataclass
class Limits:
    max_question_chars: int = 4000
    rate_limit_per_minute: int = 30
    max_upload_bytes: int = 50 * 1024 * 1024


@dataclass
class Settings:
    enterprise_name: str
    scope: str
    data_dir: Path
    users: dict[str, User] = field(default_factory=dict)
    state_dir: Path | None = None  # None: <data_dir>/state (gitignored); load_config defaults outside the tree


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Harness:
    def __init__(
        self, settings: Settings, router: ModelRouter, budgets: Budgets | None = None, limits: Limits | None = None
    ):
        self.settings = settings
        self.router = router
        self.budgets = budgets or Budgets()
        self.limits = limits or Limits()
        d = Path(settings.data_dir)
        self.data_dir = d
        self.files_dir = d / "files"
        self.state_dir = Path(settings.state_dir) if settings.state_dir else d / "state"
        self.uploads_dir = self.state_dir / "uploads"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        manifest_path = d / "permissions.json"
        rules = PermissionsManifest.from_file(manifest_path).rules if manifest_path.exists() else {}
        overlay = read_state(self.state_dir / "permissions.json", "permissions", _overlay) or {}
        self.manifest = PermissionsManifest(rules, overlay)
        self.catalogue = Catalogue(self.files_dir, self.manifest, {"uploads": self.uploads_dir})
        self.registry = FormulaRegistry()
        self.kernels = KernelStore(self.registry)
        self.kernels.on_flagged.append(self._kernels_flagged)
        self.drafts: dict[str, tuple[str, Formula]] = {}
        self.conversations: dict[str, list[Message]] = {}
        self._load_formulas()
        self._load_kernels()
        # seeds or formulas may have changed since kernels were approved: re-run every worked example on boot
        self.kernels.reverify_all(cause="boot")
        self.save_state()
        self.catalogue.ingest_all()

    # ---------- loading and persistence ----------
    def _load_formulas(self) -> None:
        items = read_state(self.state_dir / "formulas.json", "formulas", _formula_items)
        if items is None:
            seed = self.data_dir / "formulas.json"
            items = _formula_items(json.loads(seed.read_text())) if seed.exists() else []
        self.registry.load(items)

    def _load_kernels(self) -> None:
        items = read_state(self.state_dir / "kernels.json", "kernels", _kernel_items)
        if items is not None:
            self.kernels.restore(items)
            return
        for layer in ("domain", "enterprise"):
            folder = self.data_dir / "kernels" / layer
            for p in sorted(folder.glob("*.json")) if folder.exists() else []:
                data = json.loads(p.read_text())
                data["layer"] = layer
                k = self.kernels.propose(Kernel.from_dict({**data, "status": "draft", "approval_hash": ""}))
                self.kernels.approve(layer, k.name, None, "deployment")

    def save_state(self) -> None:
        with self._lock:
            write_state(self.state_dir / "formulas.json", "formulas", self.registry.dump())
            write_state(self.state_dir / "kernels.json", "kernels", self.kernels.dump())
            write_state(self.state_dir / "permissions.json", "permissions", self.manifest.overlay)

    def _kernels_flagged(self, kernels: list[Kernel], cause: str) -> None:
        self.audit.append(
            "kernels_flagged",
            {
                "cause": cause,
                "kernels": [
                    {"name": k.name, "layer": k.layer, "owner": k.owner, "version": k.version, "note": k.flag_note}
                    for k in kernels
                ],
            },
        )
        log.warning(
            "kernels lost approval after re-verify", extra={"cause": cause, "kernels": [k.name for k in kernels]}
        )

    def versions(self) -> dict:
        roles = dict(self.router.roles.items())
        k = {
            layer: sorted(f"{x.name}@{x.version}" for x in self.kernels.all() if x.layer == layer and x.approved)
            for layer in ("domain", "enterprise")
        }
        providers = {
            name: a.available() for name, a in self.router.adapters.items() if name in self.router.allowed_providers
        }
        return {
            "roles": roles,
            "kernels": k,
            "standing_rules": rules_version(self.settings.enterprise_name, self.settings.scope),
            "providers_ready": providers,
        }

    def ready(self) -> tuple[bool, str]:
        """Ready when at least one approved, configured orchestrator model can be called now."""
        try:
            models = self.router.candidates("orchestrator", {"internal"})
        except PolicyError as exc:
            return False, str(exc)
        return True, ", ".join(m.name for m in models)

    # ---------- users ----------
    def authenticate(self, token: str) -> User | None:
        h = hash_token(token)
        for u in self.settings.users.values():
            if u.token_sha256 == h:
                return u
        return None

    def session(self, user: User) -> Session:
        return Session(self, user.id, user.groups)

    def ask(self, user: User, question: str, conversation_id: str) -> TurnResult:
        if not question.strip():
            raise ValueError("the question is empty")
        if len(question) > self.limits.max_question_chars:
            raise ValueError(f"the question is longer than {self.limits.max_question_chars} characters")
        history = self.conversations.setdefault(f"{user.id}:{conversation_id}", [])
        result = self.session(user).ask(question, history[-10:])
        history.append(Message("user", question))
        history.append(Message("assistant", result.answer))
        return result

    # ---------- uploads ----------
    def upload(
        self, user: User, filename: str, data: bytes, share_groups: list[str], data_class: str
    ) -> tuple[CatalogueEntry | None, str | None]:
        check_data_class(data_class)
        if len(data) > self.limits.max_upload_bytes:
            raise ValueError(f"file is larger than {self.limits.max_upload_bytes} bytes")
        safe = Path(filename).name
        if not safe or safe.startswith("."):
            raise ValueError("bad file name")
        dest = self.uploads_dir / user.id / safe
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        rel = self.catalogue.rel_path(dest)
        readers = [user.id] + [f"group:{g}" for g in share_groups if g in user.groups]
        self.manifest.set(rel, FileAccess(owner=user.id, readers=readers, data_class=data_class))
        entry = self.catalogue.ingest(dest)
        self.save_state()
        failure = self.catalogue.failures.get(rel)
        self.audit.append("file_ingested", {"user": user.id, "path": rel, "ok": entry is not None, "failure": failure})
        return entry, failure

    # ---------- formulas ----------
    def stage_formula(self, user_id: str, f: Formula) -> str:
        did = new_draft_id()
        self.drafts[did] = (user_id, f)
        return did

    def approve_formula_draft(self, user: User, draft_id: str) -> Formula:
        if draft_id not in self.drafts:
            raise KeyError(draft_id)
        owner, f = self.drafts[draft_id]
        if owner != user.id:
            raise PermissionError("only the owner can approve this draft")
        saved = self.registry.save(f)
        del self.drafts[draft_id]
        self.save_state()
        self.audit.append(
            "formula_saved",
            {"user": user.id, "formula": saved.qualified, "version": saved.version, "status": saved.status},
        )
        return saved

    def publish_enterprise_formula(self, admin: User, f: Formula) -> tuple[Formula, list[str]]:
        """Publish or change an enterprise formula; kernels whose examples no longer reproduce lose approval."""
        if not admin.admin:
            raise PermissionError("admins only")
        if f.namespace != ENTERPRISE:
            raise FormulaError("an enterprise formula must use the enterprise namespace")
        before = {(k.layer, k.owner, k.name) for k in self.kernels.all() if k.status == "flagged"}
        saved = self.registry.save(f)
        flagged = [
            k.name for k in self.kernels.all() if k.status == "flagged" and (k.layer, k.owner, k.name) not in before
        ]
        self.save_state()
        self.audit.append(
            "formula_published",
            {"user": admin.id, "formula": saved.qualified, "version": saved.version, "kernels_flagged": flagged},
        )
        return saved, flagged

    def review_formula(self, admin: User, qualified: str, approved: bool) -> Formula:
        f = self.registry.clear_review(qualified, approved, admin.id)
        self.save_state()
        self.audit.append("formula_reviewed", {"user": admin.id, "formula": f.qualified, "status": f.status})
        return f


def _formula_items(items: object) -> list[dict]:
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("formulas must be a list of objects")
    for d in items:  # parse now so a corrupt state file is detected (and quarantined) before anything uses it
        try:
            Formula.from_dict(d)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"bad formula record: {exc}") from None
    return items


def _kernel_items(items: object) -> list[dict]:
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("kernels must be a list of objects")
    for d in items:
        try:
            Kernel.from_dict(d)
        except (KeyError, TypeError, KernelError) as exc:
            raise ValueError(f"bad kernel record: {exc}") from None
    return items


def _overlay(items: object) -> dict:
    if not isinstance(items, dict):
        raise ValueError("permissions overlay must be an object")
    return PermissionsManifest({}, items).overlay


def build_router(cfg: HarnessConfig, client: httpx.Client | None = None) -> ModelRouter:
    providers = [
        ProviderConfig(
            name=p.name,
            kind=p.kind,
            base_url=p.base_url,
            api_key_env=p.api_key_env,
            timeout=p.timeout,
            extra_headers=dict(p.extra_headers),
        )
        for p in cfg.providers
    ]
    adapters: dict[str, ModelAdapter] = {p.name: build_adapter(p, client) for p in providers}
    profiles = [
        ModelProfile(
            name=m.name,
            provider=m.provider,
            model=m.model,
            context_tokens=m.context_tokens,
            supports_tools=m.supports_tools,
            data_classes=set(m.data_classes),
            input_cost_per_mtok=m.input_cost_per_mtok,
            output_cost_per_mtok=m.output_cost_per_mtok,
            max_output_tokens=m.max_output_tokens,
        )
        for m in cfg.models
    ]
    return ModelRouter(adapters, profiles, {r: list(v) for r, v in cfg.roles.items()}, set(cfg.allowed_providers))


def load_config(path: Path, client: httpx.Client | None = None) -> Harness:
    """Validate the config in full (schema, references, token hashes, directories), then boot the harness."""
    cfg = read_config(Path(path))
    data_dir, state_dir = resolve_dirs(cfg, Path(path))
    users = {
        u.id: User(
            id=u.id, name=u.name or u.id, groups=set(u.groups), token_sha256=resolve_token_hash(u), admin=u.admin
        )
        for u in cfg.users
    }
    settings = Settings(
        enterprise_name=cfg.enterprise_name, scope=cfg.scope, data_dir=data_dir, users=users, state_dir=state_dir
    )
    b, lim = cfg.budgets, cfg.limits
    h = Harness(
        settings,
        build_router(cfg, client),
        Budgets(b.max_rounds, b.max_tokens, b.max_seconds, b.worker_rounds, b.max_workers),
        Limits(lim.max_question_chars, lim.rate_limit_per_minute, lim.max_upload_bytes),
    )
    log.info(
        "harness booted",
        extra={
            "enterprise": cfg.enterprise_name,
            "data_dir": str(data_dir),
            "state_dir": str(state_dir),
            "files": len(h.catalogue.entries),
        },
    )
    return h
