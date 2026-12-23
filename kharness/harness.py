"""The harness container: loads an enterprise deployment from config and wires every component together.

Shipped data (``data_dir``: files, permissions, seed formulas and kernels) is only ever read. Everything written at
run time (uploads, upload permissions, approved formulas and kernels, the audit log) goes to ``state_dir``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from . import knowledge
from .adapters.base import ModelAdapter, ProviderConfig, build_adapter
from .audit import AuditLog
from .catalogue import Catalogue, CatalogueEntry, FileAccess, ParseLimits, PermissionsManifest
from .config import (
    ConfigError,
    HarnessConfig,
    VisionSpec,
    ensure_outside,
    parse_expiry,
    read_config,
    resolve_dirs,
    resolve_token_hash,
)
from .formulas import ENTERPRISE, Formula, FormulaError, FormulaRegistry, FormulaSpec, validate_expression
from .history import ConversationStore
from .kernels import Kernel, KernelError, KernelExample, KernelSpec, KernelStore
from .notebook import SCOPES, Note, Notebook
from .orchestrator import Budgets, Session, TurnResult, new_draft_id, rules_version
from .router import ModelProfile, ModelRouter
from .state import read_state, write_states
from .types import PolicyError, check_data_class

log = logging.getLogger("kharness")


@dataclass
class User:
    id: str
    name: str
    groups: set[str]
    token_sha256: str
    admin: bool = False
    token_expires: datetime | None = None  # the main token works until this time; None: no expiry
    # further (hash, expiry) pairs, so a token can be rotated: the new one is added, the old one expires
    more_tokens: tuple[tuple[str, datetime | None], ...] = ()

    def token_hashes(self, now: datetime) -> list[str]:
        """The token hashes this user may sign in with at ``now``: expired ones are left out."""
        pairs = [(self.token_sha256, self.token_expires), *self.more_tokens]
        return [h for h, expires in pairs if expires is None or now < expires]


@dataclass
class Limits:
    max_question_chars: int = 4000
    rate_limit_per_minute: int = 30
    max_upload_bytes: int = 50 * 1024 * 1024
    max_history_turns: int = 5
    max_conversations_per_user: int = 50
    conversation_ttl_seconds: float = 86_400.0
    notebook_max_records: int = 200  # live records per notebook scope (permanent, chat)
    notebook_max_bytes: int = 32 * 1024  # serialised size of one scope's live records
    max_cells: int = ParseLimits.max_cells
    max_pdf_pages: int = ParseLimits.max_pages
    max_unzipped_bytes: int = ParseLimits.max_unzipped_bytes


@dataclass
class Settings:
    enterprise_name: str
    scope: str
    data_dir: Path  # shipped files, permissions, seeds: only ever read
    state_dir: Path  # everything written at run time; must lie outside data_dir
    users: dict[str, User] = field(default_factory=dict)
    allow_missing_permissions: bool = False  # True: boot without permissions.json (then only admins read files)
    # True: a corrupt state file is moved aside (and the reset audited) and the seed used; False: boot stops
    allow_state_reset: bool = False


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
        # wall clock for token expiry (time zone aware); tests replace it
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)
        d = Path(settings.data_dir)
        self.data_dir = d
        self.files_dir = d / "files"
        # every write below goes under state_dir (state files, audit log, uploads): refusing a state_dir inside
        # data_dir here is what keeps the shipped data read-only
        ensure_outside(settings.state_dir, d)
        self.state_dir = Path(settings.state_dir).resolve()
        self.uploads_dir = self.state_dir / "uploads"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()  # re-entrant: save_state writes the drafts too
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        manifest_path = d / "permissions.json"
        if manifest_path.exists():
            rules = PermissionsManifest.from_file(manifest_path).rules
        elif settings.allow_missing_permissions:
            log.warning(
                "no permissions manifest; every shipped file is readable by admins only",
                extra={"expected": str(manifest_path)},
            )
            rules = {}
        else:
            raise ConfigError(
                f"permissions manifest {manifest_path} does not exist; add it, or set "
                '"allow_missing_permissions": true in the config to boot with every file readable by admins only'
            )
        overlay = self._read_state("permissions.json", "permissions", _overlay) or {}
        self.manifest = PermissionsManifest(rules, overlay)
        lim = self.limits
        parse_limits = ParseLimits(lim.max_cells, lim.max_pdf_pages, lim.max_unzipped_bytes)
        self.catalogue = Catalogue(self.files_dir, self.manifest, {"uploads": self.uploads_dir}, parse_limits)
        self.registry = FormulaRegistry()
        self.kernels = KernelStore(self.registry)
        self.kernels.on_flagged.append(self._kernels_flagged)
        # formula drafts waiting for their owner's approval: kept in drafts.json, so a restart does not lose them
        self.drafts: dict[str, tuple[str, Formula]] = self._read_state("drafts.json", "drafts", _draft_items) or {}
        lim = self.limits
        # the model's notebook; the project is this deployment (its enterprise name), never a model argument
        on_reset = self._state_reset if settings.allow_state_reset else None
        self.notebook = Notebook(
            self.state_dir / "notebook",
            settings.enterprise_name,
            lim.notebook_max_records,
            lim.notebook_max_bytes,
            on_reset,
        )
        # renaming enterprise_name leaves the permanent notebooks under the old name: say so, never mix them in
        for old, count in self.notebook.foreign_projects().items():
            log.warning(
                "%d permanent notebook(s) belong to the earlier project name %r and are not read under %r; "
                "to keep them, run: kharness rekey-notebook --config <config> --from %r",
                count,
                old,
                settings.enterprise_name,
                old,
            )
            self.audit.append("notebooks_under_other_project", {"project": old, "count": count})
        # conversations live in memory, so none survives a restart: neither does any chat notebook
        cleared = self.notebook.end_all_chats()
        if cleared:
            self.audit.append("chat_notebooks_cleared", {"cause": "boot", "count": cleared})
        self.conversations = ConversationStore(
            lim.max_history_turns,
            lim.max_conversations_per_user,
            lim.conversation_ttl_seconds,
            on_drop=self._conversation_dropped,
        )
        self._load_formulas()
        self._load_kernels()
        # seeds or formulas may have changed since kernels were approved: re-run every worked example on boot
        self.kernels.reverify_all(cause="boot")
        self.save_state()
        self.catalogue.ingest_all()
        # the drawing reader's declared vision model (None: not configured) and the HTTP client it is called with
        self.vision: VisionSpec | None = None
        self.http_client: httpx.Client | None = None

    # ---------- loading and persistence ----------
    def _read_state(self, name: str, kind: str, parse: Callable[[Any], Any]) -> Any | None:
        on_reset = self._state_reset if self.settings.allow_state_reset else None
        return read_state(self.state_dir / name, kind, parse, on_reset)

    def _state_reset(self, path: Path, moved_to: Path, reason: str) -> None:
        self.audit.append("state_reset", {"file": path.name, "moved_to": moved_to.name, "reason": reason[:500]})

    def _load_formulas(self) -> None:
        items = self._read_state("formulas.json", "formulas", _formula_items)
        if items is not None:
            self.registry.load(items)
            return
        seed = self.data_dir / "formulas.json"
        if seed.exists():
            try:
                self.registry.load(_seed_formulas(seed), seed=True)
            except FormulaError as exc:
                raise SeedError(f"seed formulas {seed}: {exc}") from None

    def _load_kernels(self) -> None:
        items = self._read_state("kernels.json", "kernels", _kernel_items)
        if items is not None:
            self.kernels.restore(items)
            return
        for layer in ("domain", "enterprise"):
            folder = self.data_dir / "kernels" / layer
            for p in sorted(folder.glob("*.json")) if folder.exists() else []:
                k = _seed_kernel(p, layer)
                try:
                    k = self.kernels.propose(k)
                    self.kernels.approve(layer, k.name, None, "deployment")
                except KernelError as exc:
                    raise SeedError(f"seed kernel {p}: {exc}") from None

    def save_state(self) -> None:
        """Save the formulas, kernels, permission rules and drafts together: all of them, or on an error none."""
        with self._lock:
            write_states(
                [
                    (self.state_dir / "formulas.json", "formulas", self.registry.dump()),
                    (self.state_dir / "kernels.json", "kernels", self.kernels.dump()),
                    (self.state_dir / "permissions.json", "permissions", self.manifest.overlay),
                    self._drafts_state(),
                ]
            )

    def _drafts_state(self) -> tuple[Path, str, list[dict]]:
        items = [{"draft_id": d, "owner": owner, "formula": f.to_dict()} for d, (owner, f) in self.drafts.items()]
        return self.state_dir / "drafts.json", "drafts", items

    def _save_drafts(self) -> None:
        with self._lock:
            write_states([self._drafts_state()])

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
        """The user this token belongs to, or None. Hashes are compared in constant time; an expired token fails."""
        h = hash_token(token)
        now = self.now()
        for u in self.settings.users.values():
            if any(hmac.compare_digest(known, h) for known in u.token_hashes(now)):
                return u
        return None

    def session(self, user: User, conversation_id: str | None = None) -> Session:
        return Session(self, user.id, user.groups, user.admin, conversation_id)

    def _conversation_dropped(self, user_id: str, conversation_id: str) -> None:
        if self.notebook.end_chat(user_id, conversation_id):
            self.audit.append("chat_notebook_cleared", {"user": user_id, "conversation": conversation_id})

    def end_conversation(self, user: User, conversation_id: str) -> bool:
        """End a chat: its history and its chat notebook are dropped; the permanent notebook stays."""
        kept = self.conversations.end(user.id, conversation_id)
        self.audit.append("conversation_ended", {"user": user.id, "conversation": conversation_id})
        return kept

    def notes(self, user_id: str, conversation_id: str | None, scopes: Iterable[str] = SCOPES) -> list[Note]:
        """The live notes of a user's notebook, read after the conversation store drops every expired chat, so an
        expired chat's notes are gone at once, not only at the next ask."""
        self.conversations.sweep()
        return self.notebook.notes(user_id, conversation_id, scopes)

    def resolve_document(self, user_id: str, groups: set[str], admin: bool, ref: str) -> str | None:
        """The path of the file a note names (by file id or path), when this user may read it; else None."""
        with self.catalogue.lock:
            for fid in self.catalogue.permitted(user_id, groups, admin):
                entry = self.catalogue.entry(fid)
                if ref in (fid, entry.path):
                    return entry.path
        return None

    def ask(self, user: User, question: str, conversation_id: str) -> TurnResult:
        if not question.strip():
            raise ValueError("the question is empty")
        if len(question) > self.limits.max_question_chars:
            raise ValueError(f"the question is longer than {self.limits.max_question_chars} characters")
        history, classes = self.conversations.context(user.id, conversation_id)
        session = self.session(user, conversation_id)
        result = session.ask(question, history, classes)
        self.conversations.record(
            user.id, conversation_id, question, result.answer, session.data_classes(), session.reply
        )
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
        with self._lock:
            self.drafts[did] = (user_id, f)
            try:
                self._save_drafts()
            except BaseException:
                del self.drafts[did]
                raise
        return did

    def approve_formula_draft(self, user: User, draft_id: str) -> Formula:
        with self._lock:
            if draft_id not in self.drafts:
                raise KeyError(draft_id)
            owner, draft = self.drafts[draft_id]
            if owner != user.id:
                raise PermissionError("only the owner can approve this draft")
            before = self.drafts
            self.drafts = {d: kept for d, kept in before.items() if d != draft_id}
            try:
                saved = self._change(lambda f, _: f.save(Formula.from_dict(draft.to_dict())))
            except BaseException:
                self.drafts = before
                raise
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
        out = self._publish(admin, knowledge.Load([("", f)], [], []))
        if out.errors:
            raise FormulaError("; ".join(i.error if i.name == f.name else f"{i.name}: {i.error}" for i in out.errors))
        saved, flagged = self.registry.get(f.qualified), [k["name"] for k in out.effects["kernels_flagged"]]
        self.audit.append(
            "formula_published",
            {"user": admin.id, "formula": saved.qualified, "version": saved.version, "kernels_flagged": flagged},
        )
        return saved, flagged

    def load_knowledge(self, admin: User, files: list[tuple[str, bytes]], publish: bool) -> dict[str, Any]:
        """Check an admin's files of formulas and kernels, and publish them when asked and nothing is wrong.

        Whole or not at all: with one error nothing is published, and the result names every error.
        """
        if not admin.admin:
            raise PermissionError("admins only")
        load = knowledge.read(files, admin.id)
        if not publish:
            return knowledge.plan(load, self.registry, self.kernels, admin.id).view(False)
        out = self._publish(admin, load)
        if not out.errors:
            done = [f"{i.kind} {i.name}@{i.version}" for i in out.items if i.change != "unchanged"]
            self.audit.append(
                "knowledge_published",
                {
                    "user": admin.id,
                    "files": [name for name, _ in files],
                    "published": done,
                    "kernels_flagged": [k["name"] for k in out.effects["kernels_flagged"]],
                    "user_formulas_stopped": out.effects["user_formulas_stopped"],
                },
            )
        return out.view(not out.errors)

    def _publish(self, admin: User, load: knowledge.Load) -> knowledge.Outcome:
        """Try a load on a copy and, when it has no error, put that copy in place at once and save it."""
        with self._lock, self.registry.lock:  # nothing else changes between the trial and the change
            out = knowledge.plan(load, self.registry, self.kernels, admin.id)
            if out.errors:
                return out
            before = {self.kernels.key(k) for k in self.kernels.all() if k.status == "flagged"}
            self._replace(out.registry, out.kernels)
        flagged = [k for k in self.kernels.all() if k.status == "flagged" and self.kernels.key(k) not in before]
        if flagged:
            self._kernels_flagged(flagged, f"published by {admin.id}")
        return out

    def _change[T](self, change: Callable[[FormulaRegistry, KernelStore], T]) -> T:
        """Make a change on copies of the formulas and kernels and put them in place saved, or not at all."""
        flagged: list[tuple[list[Kernel], str]] = []
        with self._lock, self.registry.lock:
            trial = self.registry.copy()
            store = self.kernels.copy(trial)
            store.on_flagged.append(lambda kernels, cause: flagged.append((kernels, cause)))
            result = change(trial, store)
            self._replace(trial, store)
        for kernels, cause in flagged:
            self._kernels_flagged(kernels, cause)
        return result

    def _replace(self, registry: FormulaRegistry, kernels: KernelStore) -> None:
        """Put changed copies of the formulas and kernels in place and save them; not saved, nothing changes."""
        old_formulas, old_kernels = self.registry.adopt(registry), self.kernels.adopt(kernels)
        try:
            self.save_state()
        except BaseException:
            self.registry.put_back(old_formulas)
            self.kernels.put_back(old_kernels)
            raise

    def withdraw_formula(self, admin: User, name: str) -> dict[str, Any]:
        """Take an enterprise formula out of use; kernels and user formulas that need it stop too."""
        return self._withdraw(admin, "formula", name, lambda f, _: f.withdraw(f"{ENTERPRISE}.{name}", admin.id))

    def withdraw_kernel(self, admin: User, layer: str, name: str) -> dict[str, Any]:
        return self._withdraw(admin, "kernel", name, lambda _, k: k.withdraw(layer, name, admin.id))

    def _withdraw(
        self, admin: User, kind: str, name: str, withdraw: Callable[[FormulaRegistry, KernelStore], object]
    ) -> dict[str, Any]:
        if not admin.admin:
            raise PermissionError("admins only")
        with self._lock, self.registry.lock:
            trial = self.registry.copy()
            store = self.kernels.copy(trial)
            withdraw(trial, store)
            effects = knowledge.effects(self.registry, self.kernels, trial, store)
            self._replace(trial, store)
        result = {"withdrawn": name, **effects}
        self.audit.append(f"{kind}_withdrawn", {"user": admin.id, **result})
        return result

    def review_formula(self, admin: User, qualified: str, approved: bool) -> Formula:
        f = self._change(lambda formulas, _: formulas.clear_review(qualified, approved, admin.id))
        self.audit.append("formula_reviewed", {"user": admin.id, "formula": f.qualified, "status": f.status})
        return f

    # ---------- a user's own kernels ----------
    def approve_kernel(self, user: User, name: str) -> Kernel:
        k = self._change(lambda _, kernels: kernels.approve("user", name, user.id, user.id))
        record = {"user": user.id, "kernel": name, "version": k.version, "hash": k.approval_hash}
        self.audit.append("kernel_approved", record)
        return k

    def retire_kernel(self, user: User, name: str) -> Kernel:
        k = self._change(lambda _, kernels: kernels.retire(name, user.id))
        self.audit.append("kernel_retired", {"user": user.id, "kernel": name})
        return k


class SeedError(ConfigError):
    """A shipped seed file (formulas.json, kernels/*/*.json) is malformed; the message names the file and field."""


def _read_seed_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise SeedError(f"seed file {path} is not UTF-8 text: {exc}") from None
    except ValueError as exc:
        raise SeedError(f"seed file {path} is not valid JSON: {exc}") from None


def _seed_kernel(path: Path, layer: str) -> Kernel:
    """Validate one seed kernel file; any problem is a SeedError naming the file and the field."""
    data = _read_seed_json(path)
    if not isinstance(data, dict):
        raise SeedError(f"seed kernel {path}: expected a JSON object, got {type(data).__name__}")
    body = {k: v for k, v in data.items() if k not in knowledge.KERNEL_META}
    try:
        spec = KernelSpec.model_validate(body)
    except ValidationError as exc:
        raise SeedError(f"seed kernel {path}: {knowledge.reasons(exc)}") from None
    author = data.get("author", "deployment")
    if not isinstance(author, str) or not author:
        raise SeedError(f"seed kernel {path}: field author: must be a non-empty string")
    return Kernel(
        name=spec.name,
        purpose=spec.purpose,
        when_to_use=spec.when_to_use,
        steps=list(spec.steps),
        examples=[KernelExample(e.formula, dict(e.inputs), e.expected, e.tolerance) for e in spec.examples],
        layer=layer,
        author=author,
        source=spec.source.strip(),
    )


def _seed_formulas(path: Path) -> list[dict]:
    """Validate the seed formulas file; any problem is a SeedError naming the file, the entry and the field."""
    data = _read_seed_json(path)
    if not isinstance(data, list):
        raise SeedError(f"seed formulas {path}: expected a JSON list of formulas, got {type(data).__name__}")
    out = []
    for i, d in enumerate(data):
        where = f"seed formulas {path}: entry {i + 1}"
        if not isinstance(d, dict):
            raise SeedError(f"{where}: expected a JSON object")
        namespace = d.get("namespace", ENTERPRISE)
        if namespace != ENTERPRISE and not (isinstance(namespace, str) and namespace.startswith("user.")):
            raise SeedError(f"{where}: field namespace: must be 'enterprise' or 'user.<id>'")
        try:
            spec = FormulaSpec.model_validate({k: v for k, v in d.items() if k not in knowledge.FORMULA_META})
        except ValidationError as exc:
            raise SeedError(f"{where} ({d.get('name', '?')}): {knowledge.reasons(exc)}") from None
        author = d.get("author", "deployment")
        if not isinstance(author, str) or not author:
            raise SeedError(f"{where}: field author: must be a non-empty string")
        try:
            validate_expression(spec.expression)
        except FormulaError as exc:
            raise SeedError(f"{where} ({spec.name}): field expression: {exc}") from None
        out.append(spec.build(namespace, author).to_dict())
    return out


def _draft_items(items: object) -> dict[str, tuple[str, Formula]]:
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise ValueError("drafts must be a list of objects")
    out: dict[str, tuple[str, Formula]] = {}
    for d in items:
        try:
            draft_id, owner, formula = d["draft_id"], d["owner"], d["formula"]
            if not isinstance(draft_id, str) or not isinstance(owner, str) or not isinstance(formula, dict):
                raise TypeError("draft_id and owner must be strings and formula an object")
            out[draft_id] = (owner, Formula.from_dict(formula))
        except (KeyError, TypeError) as exc:
            raise ValueError(f"bad draft record: {exc}") from None
    return out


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
            reasoning_field=p.reasoning_field,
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
            request_fields=dict(m.request_fields),
        )
        for m in cfg.models
    ]
    return ModelRouter(adapters, profiles, {r: list(v) for r, v in cfg.roles.items()}, set(cfg.allowed_providers))


def unknown_owners(data_dir: Path, user_ids: set[str] | dict[str, Any]) -> list[str]:
    """Owners that the shipped permissions manifest names but the config does not declare as users.

    An owner is a user id (the owner always reads the file), so a manifest naming one the config lacks is a mismatch
    between the data and the config: boot and check-config refuse it. No manifest means no owners.
    """
    path = Path(data_dir) / "permissions.json"
    if not path.exists():
        return []
    try:
        rules = PermissionsManifest.from_file(path).rules
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return sorted({str(rule["owner"]) for rule in rules.values()} - set(user_ids))


def load_config(path: Path, client: httpx.Client | None = None) -> Harness:
    """Validate the config in full (schema, references, token hashes, directories), then boot the harness."""
    cfg = read_config(Path(path))
    data_dir, state_dir = resolve_dirs(cfg, Path(path))
    users = {
        u.id: User(
            id=u.id,
            name=u.name or u.id,
            groups=set(u.groups),
            token_sha256=resolve_token_hash(u),
            admin=u.admin,
            token_expires=parse_expiry(u.token_expires) if u.token_expires else None,
            more_tokens=tuple((t.sha256, parse_expiry(t.expires) if t.expires else None) for t in u.tokens),
        )
        for u in cfg.users
    }
    owners = unknown_owners(data_dir, users)
    if owners:
        raise ConfigError(f"{data_dir / 'permissions.json'} names owners that are not users of this config: {owners}")
    settings = Settings(
        enterprise_name=cfg.enterprise_name,
        scope=cfg.scope,
        data_dir=data_dir,
        state_dir=state_dir,
        users=users,
        allow_missing_permissions=cfg.allow_missing_permissions,
        allow_state_reset=cfg.allow_state_reset,
    )
    b, lim = cfg.budgets, cfg.limits
    h = Harness(
        settings,
        build_router(cfg, client),
        Budgets(b.max_rounds, b.max_tokens, b.max_seconds, b.worker_rounds, b.max_workers),
        Limits(  # by keyword, so a field added to Limits can never shift another's value
            max_question_chars=lim.max_question_chars,
            rate_limit_per_minute=lim.rate_limit_per_minute,
            max_upload_bytes=lim.max_upload_bytes,
            max_history_turns=lim.max_history_turns,
            max_conversations_per_user=lim.max_conversations_per_user,
            conversation_ttl_seconds=lim.conversation_ttl_seconds,
            notebook_max_records=lim.notebook_max_records,
            notebook_max_bytes=lim.notebook_max_bytes,
            max_cells=lim.max_cells,
            max_pdf_pages=lim.max_pdf_pages,
            max_unzipped_bytes=lim.max_unzipped_bytes,
        ),
    )
    h.vision, h.http_client = cfg.vision, client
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
