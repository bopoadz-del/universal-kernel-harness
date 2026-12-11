"""The harness container: loads an enterprise deployment from config and wires every component together."""
from __future__ import annotations

import hashlib
import json
import re
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .adapters.base import ModelAdapter, ProviderConfig, build_adapter
from .audit import AuditLog
from .catalogue import Catalogue, FileAccess, PermissionsManifest
from .formulas import Formula, FormulaRegistry
from .kernels import Kernel, KernelStore
from .orchestrator import Budgets, Session, new_draft_id
from .router import ModelProfile, ModelRouter
from .types import Message


@dataclass
class User:
    id: str
    name: str
    groups: set[str]
    token_sha256: str
    admin: bool = False


@dataclass
class Settings:
    enterprise_name: str
    scope: str
    data_dir: Path
    users: dict[str, User] = field(default_factory=dict)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Harness:
    def __init__(self, settings: Settings, router: ModelRouter, budgets: Budgets | None = None):
        self.settings = settings
        self.router = router
        self.budgets = budgets or Budgets()
        d = Path(settings.data_dir)
        self.files_dir = d / "files"
        self.state_dir = d / "state"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = d / "permissions.json"
        self.manifest_path = manifest_path
        self.manifest = PermissionsManifest.from_file(manifest_path) if manifest_path.exists() else PermissionsManifest({})
        self.catalogue = Catalogue(self.files_dir, self.manifest)
        self.registry = FormulaRegistry()
        self.kernels = KernelStore(self.registry)
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        self.drafts: dict[str, tuple[str, Formula]] = {}
        self.conversations: dict[str, list[Message]] = {}
        self._lock = threading.Lock()
        self._load_formulas(d)
        self._load_kernels(d)
        self.catalogue.ingest_all()

    # ---------- loading and persistence ----------
    def _load_formulas(self, d: Path) -> None:
        state = self.state_dir / "formulas.json"
        seed = d / "formulas.json"
        source = state if state.exists() else seed
        if source.exists():
            self.registry.load(json.loads(source.read_text()))

    def _load_kernels(self, d: Path) -> None:
        state = self.state_dir / "kernels.json"
        if state.exists():
            self.kernels.restore(json.loads(state.read_text()))
            return
        for layer in ("domain", "enterprise"):
            folder = d / "kernels" / layer
            for p in sorted(folder.glob("*.json")) if folder.exists() else []:
                data = json.loads(p.read_text())
                data["layer"] = layer
                k = self.kernels.propose(Kernel.from_dict({**data, "status": "draft", "approval_hash": ""}))
                self.kernels.approve(layer, k.name, None, "deployment")
        self.save_state()

    def save_state(self) -> None:
        with self._lock:
            (self.state_dir / "formulas.json").write_text(json.dumps(self.registry.dump(), indent=1))
            (self.state_dir / "kernels.json").write_text(json.dumps(self.kernels.dump(), indent=1))
            self.manifest_path.write_text(json.dumps(self.manifest.rules, indent=1))

    def versions(self) -> dict:
        roles = {r: names for r, names in self.router.roles.items()}
        k = {layer: sorted(f"{x.name}@{x.version}" for x in self.kernels.all() if x.layer == layer and x.approved)
             for layer in ("domain", "enterprise")}
        providers = {name: a.available() for name, a in self.router.adapters.items()
                     if name in self.router.allowed_providers}
        return {"roles": roles, "kernels": k, "standing_rules": "v1", "providers_ready": providers}

    # ---------- users ----------
    def authenticate(self, token: str) -> User | None:
        h = hash_token(token)
        for u in self.settings.users.values():
            if u.token_sha256 == h:
                return u
        return None

    def session(self, user: User) -> Session:
        return Session(self, user.id, user.groups)

    def ask(self, user: User, question: str, conversation_id: str):
        history = self.conversations.setdefault(f"{user.id}:{conversation_id}", [])
        result = self.session(user).ask(question, history[-10:])
        history.append(Message("user", question))
        history.append(Message("assistant", result.answer))
        return result

    # ---------- uploads ----------
    def upload(self, user: User, filename: str, data: bytes, share_groups: list[str], data_class: str):
        safe = Path(filename).name
        if not safe or safe.startswith("."):
            raise ValueError("bad file name")
        rel = Path("uploads") / user.id / safe
        dest = self.files_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        readers = [user.id] + [f"group:{g}" for g in share_groups if g in user.groups]
        self.manifest.set(str(rel), FileAccess(owner=user.id, readers=readers, data_class=data_class))
        entry = self.catalogue.ingest(dest)
        self.save_state()
        self.audit.append("file_ingested", {"user": user.id, "path": str(rel), "ok": entry is not None,
                                            "failure": self.catalogue.failures.get(str(rel))})
        return entry, self.catalogue.failures.get(str(rel))

    # ---------- drafts ----------
    def stage_formula(self, user_id: str, f: Formula) -> str:
        did = new_draft_id()
        self.drafts[did] = (user_id, f)
        return did

    def approve_formula_draft(self, user: User, draft_id: str) -> Formula:
        owner, f = self.drafts[draft_id]
        if owner != user.id:
            raise PermissionError("only the owner can approve this draft")
        saved = self.registry.save(f)
        del self.drafts[draft_id]
        self.save_state()
        self.audit.append("formula_saved", {"user": user.id, "formula": saved.qualified, "version": saved.version,
                                            "status": saved.status})
        return saved


def _token_hash(u: dict) -> str:
    """A user's token hash, written in the config or read from the env var the config names."""
    if u.get("token_sha256_env"):
        value = os.environ.get(u["token_sha256_env"], "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError(f"user {u['id']}: env var {u['token_sha256_env']} must hold a sha256 hex token hash")
        return value
    value = str(u.get("token_sha256", "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError(f"user {u['id']}: token_sha256 must be a sha256 hex hash (run `kharness token`)")
    return value


def load_config(path: Path, client: httpx.Client | None = None) -> Harness:
    cfg = json.loads(Path(path).read_text())
    base = Path(path).parent
    providers = [ProviderConfig(**p) for p in cfg["providers"]]
    adapters: dict[str, ModelAdapter] = {p.name: build_adapter(p, client) for p in providers}
    profiles = []
    for m in cfg["models"]:
        m = dict(m)
        m["data_classes"] = set(m.get("data_classes", ["public", "internal"]))
        profiles.append(ModelProfile(**m))
    router = ModelRouter(adapters, profiles, cfg["roles"], set(cfg["allowed_providers"]))
    users = {u["id"]: User(id=u["id"], name=u.get("name", u["id"]), groups=set(u.get("groups", [])),
                           token_sha256=_token_hash(u), admin=u.get("admin", False)) for u in cfg["users"]}
    data_dir = Path(cfg.get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = base / data_dir
    settings = Settings(enterprise_name=cfg["enterprise_name"], scope=cfg["scope"], data_dir=data_dir, users=users)
    return Harness(settings, router, Budgets(**cfg.get("budgets", {})))
