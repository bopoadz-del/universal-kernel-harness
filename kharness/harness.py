"""The harness container: loads an enterprise deployment from config and wires every component together.

Shipped data (``data_dir``: files, permissions, seed formulas and kernels) is only ever read. Everything written at
run time (uploads, upload permissions, approved formulas and kernels, the audit log) goes to ``state_dir``.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

import httpx
from pydantic import ValidationError

from . import knowledge, providers
from .adapters.base import ModelAdapter, ProviderConfig, build_adapter
from .audit import AuditLog
from .backup import STAGE
from .calculators import CALC_MEMORY_MB, CALC_TIME_LIMIT, Calculators
from .catalogue import (
    UPLOADS,
    Catalogue,
    CatalogueEntry,
    FileAccess,
    ParsedFile,
    ParseLimits,
    PermissionsManifest,
    UnreadableFile,
    strictest,
)
from .config import (
    ConfigError,
    HarnessConfig,
    MessagingSpec,
    SpreadsheetSpec,
    VisionSpec,
    check_device_key,
    ensure_outside,
    parse_expiry,
    read_config,
    resolve_dirs,
    resolve_token_hash,
)
from .contract import UNSUPPORTED, Refusal
from .doors import MESSAGING, REMIND, SPREADSHEET
from .egress import ACTIONS, Action, ActionStore, Egress, EgressDoor, EgressLimits
from .formulas import ENTERPRISE, Formula, FormulaError, FormulaRegistry, FormulaSpec, validate_working
from .history import CHATS, ConversationStore
from .kernels import Kernel, KernelError, KernelExample, KernelSpec, KernelStore
from .memory import ConversationMemory
from .messaging import RECEIVED, Destination, Inbox, MessagingDoor, Receiver
from .notebook import SCOPES, Note, Notebook
from .orchestrator import Budgets, Session, TurnResult, new_draft_id, rules_version
from .people import People, User, hash_token, read_saved
from .router import ModelProfile, ModelRouter
from .scheduler import ReminderDoor, Scheduler, ScheduleRules
from .sheets import Column, Sheet, SheetDoor
from .state import read_state, state_lock, write_states
from .types import NotAllowedError, PolicyError, whole_text

log = logging.getLogger("kharness")
MAX_FILENAME_BYTES = 200  # leaves room under the usual 255-byte limit of a file system


def _unprintable(char: str) -> bool:
    """A character no file name should hold: control characters, line breaks, and marks that reorder what is shown."""
    return unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") or unicodedata.bidirectional(char) in (
        "LRE",
        "RLE",
        "LRO",
        "RLO",
        "PDF",
        "LRI",
        "RLI",
        "FSI",
        "PDI",
    )


def _lost_rights(before: User, now: User | None) -> bool:
    """Whether someone may no longer do or read something they could (None: they may not sign in)."""
    return now is None or not before.groups <= now.groups or (before.admin and not now.admin)


@dataclass
class Limits:
    max_question_chars: int = 4000
    rate_limit_per_minute: int = 30
    max_upload_bytes: int = 50 * 1024 * 1024
    max_history_turns: int = 5
    max_conversations_per_user: int = 50
    conversation_ttl_seconds: float = 30 * 86_400.0
    max_saved_turns: int = 200
    notebook_max_records: int = 200  # live records per notebook scope (permanent, chat)
    notebook_max_bytes: int = 32 * 1024  # serialised size of one scope's live records
    max_cells: int = ParseLimits.max_cells
    max_pdf_pages: int = ParseLimits.max_pages
    max_unzipped_bytes: int = ParseLimits.max_unzipped_bytes
    memory_max_items: int = 100  # what the model keeps for one chat (kharness/memory.py)
    memory_max_chars: int = 32 * 1024
    max_open_actions: int = EgressLimits.max_open
    approval_ttl_seconds: float = EgressLimits.approval_seconds
    actions_kept_seconds: float = EgressLimits.keep_seconds
    messages_kept: int = 500
    calc_time_limit_seconds: float = CALC_TIME_LIMIT  # one call of a checked calculator (kharness/calculators.py)
    calc_memory_mb: int = CALC_MEMORY_MB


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


T = TypeVar("T")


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
        if (self.state_dir / STAGE).exists():
            raise ConfigError(
                f"a restore into {self.state_dir} was cut short, so its state is not whole; move the directory aside "
                "and restore the backup again"
            )
        self._lock = threading.RLock()  # re-entrant: save_state writes the drafts too
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        # the config's users with what an admin changed at run time: from here on `settings.users` is who may sign in
        self.people = People(settings.users, self.state_dir, lambda: self.now(), self._set_users, self.audit.append)
        self.settings = replace(settings, users=self.people.users)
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
        self.catalogue = Catalogue(self.files_dir, self.manifest, {UPLOADS: self.uploads_dir}, parse_limits)
        # the company's calculator files, each checked against its locked hash: one that differs stops the start here
        self.calculators = Calculators(d, lim.calc_time_limit_seconds, lim.calc_memory_mb)
        self.registry = FormulaRegistry(calculators=self.calculators)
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
        self.memory = ConversationMemory(
            self.state_dir / "memory", lim.memory_max_items, lim.memory_max_chars, lambda: self.now(), on_reset
        )
        self.conversations = ConversationStore(
            self.state_dir / CHATS,
            lim.max_history_turns,
            lim.max_conversations_per_user,
            lim.conversation_ttl_seconds,
            max(lim.max_saved_turns, lim.max_history_turns),
            on_drop=self._conversation_dropped,
        )
        self.conversations.sweep()
        # a chat notebook lives as long as its conversation: one that has none (a crash in its first turn) goes
        cleared = self.notebook.end_other_chats(self.conversations.everyone())
        if cleared:
            self.audit.append("chat_notebooks_cleared", {"cause": "boot", "count": cleared})
        cleared = self.memory.end_other_chats(self.conversations.everyone())
        if cleared:
            self.audit.append("chat_memories_cleared", {"cause": "boot", "count": cleared})
        self._load_formulas()
        self._load_kernels()
        # seeds or formulas may have changed since kernels were approved: re-run every worked example on boot
        self.kernels.reverify_all(cause="boot")
        self.save_state()
        self.catalogue.clear_incoming()
        self.catalogue.ingest_all()
        self.people.save()
        # the drawing reader's declared vision model (None: not configured) and the HTTP client it is called with
        self.vision: VisionSpec | None = None
        self.http_client: httpx.Client | None = None
        # the outward doors (None: the config connects no such service) and the one way through them
        self.messaging: MessagingDoor | None = None
        self.sheets: SheetDoor | None = None
        self.inbox = Inbox(self.state_dir / "messages", lim.messages_kept)
        self.reminders = ReminderDoor()
        self.egress = Egress(
            ActionStore(self.state_dir / ACTIONS, lim.actions_kept_seconds),
            EgressLimits(lim.max_open_actions, lim.approval_ttl_seconds, lim.actions_kept_seconds),
            self.door_for,
            lambda user_id: self.settings.users.get(user_id),
            lambda user, files: files <= self.readable_sources(user),
            self.current_classes,
            self.audit.append,
            lambda: self.now(),
        )
        self.scheduler = Scheduler(self.egress, ScheduleRules(), lambda: self.now())

    # ---------- the outward doors ----------
    def connect(self, messaging: MessagingDoor | None, sheets: SheetDoor | None, rules: ScheduleRules) -> None:
        self.messaging, self.sheets = messaging, sheets
        self.scheduler = Scheduler(self.egress, rules, lambda: self.now())

    def messaging_door(self) -> MessagingDoor:
        """The messaging service, ready to be used; else a Refusal that names what is missing."""
        if self.messaging is None:
            raise Refusal(UNSUPPORTED, f"no messaging service is connected: the config has no {MESSAGING!r} setting")
        _check_secrets(self.messaging.provider)
        return self.messaging

    def sheet_door(self) -> SheetDoor:
        if self.sheets is None:
            raise Refusal(UNSUPPORTED, f"no spreadsheet is connected: the config has no {SPREADSHEET!r} setting")
        _check_secrets(self.sheets.provider)
        return self.sheets

    def door_for(self, tool: str) -> EgressDoor:
        doors: dict[str, Callable[[], EgressDoor]] = {
            REMIND: lambda: self.reminders,
            MessagingDoor.tool: self.messaging_door,
            SheetDoor.tool: self.sheet_door,
        }
        if tool not in doors:
            raise Refusal(UNSUPPORTED, f"{tool!r} is no outward action")
        return doors[tool]()

    def receive(self, headers: dict[str, str], body: bytes) -> dict[str, int]:
        """Take in one delivery of the messaging service (see kharness/messaging.py)."""
        return Receiver(
            self.messaging_door(),
            self.inbox,
            lambda user_id: self.settings.users.get(user_id),
            self._store_attachment,
            self.limits.max_upload_bytes,
            self.audit.append,
            lambda: self.now().timestamp(),
        ).take(headers, body)

    def _store_attachment(self, user: User, name: str, data: bytes, data_class: str) -> dict[str, Any]:
        """A message's attachment goes in like any upload of its user."""
        try:
            entry, failure = self.upload(user, name, data, [], data_class)
        except ValueError as exc:
            entry, failure = None, str(exc)
        return {"refused": failure} if entry is None else {"file_id": entry.file_id, "path": entry.path}

    def actions_view(self, user: User, newest: int = 50) -> list[dict[str, Any]]:
        """The user's own outward actions, newest first: every open one, and the newest of those that ended. What one
        would do is hidden once a file behind it is."""
        permitted = self.readable_sources(user)

        def shown(a: Action) -> dict[str, Any]:
            hidden = not set(a.files) <= permitted
            about = {"digest": a.digest, "consent": a.consent_level, "created": a.created, "hidden": hidden}
            view = {k: v for k, v in a.view().items() if k != "result"} if hidden else a.view()
            return view | about | ({"shown": {}} if hidden else {})

        return [shown(a) for a in self.egress.store.of_user(user.id, newest)[::-1]]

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
        with self._lock, state_lock(self.state_dir):
            write_states(
                [
                    (self.state_dir / "formulas.json", "formulas", self.registry.dump()),
                    (self.state_dir / "kernels.json", "kernels", self.kernels.dump()),
                    self._permissions_state(),
                    self._drafts_state(),
                ]
            )

    def _permissions_state(self) -> tuple[Path, str, Any]:
        # a copy, taken in one step: an upload on another thread may add a rule while the file is written
        return self.state_dir / "permissions.json", "permissions", dict(self.manifest.overlay)

    def _drafts_state(self) -> tuple[Path, str, list[dict]]:
        items = [{"draft_id": d, "owner": owner, "formula": f.to_dict()} for d, (owner, f) in self.drafts.items()]
        return self.state_dir / "drafts.json", "drafts", items

    def _save_permissions(self) -> None:
        write_states([self._permissions_state()])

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
    def _set_users(self, users: dict[str, User]) -> None:
        """Let a change of people count, and end the chats of everyone it took a right from: their earlier turns may
        hold what they could read before, and every next question would show those turns to the model again."""
        before = self.settings.users
        self.settings = replace(self.settings, users=users)
        for u in before.values():
            if _lost_rights(u, users.get(u.id)):
                self.conversations.end_all(u.id)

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
        if self.memory.end_chat(user_id, conversation_id):
            self.audit.append("chat_memory_cleared", {"user": user_id, "conversation": conversation_id})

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

    def readable_sources(self, user: User) -> set[str]:
        """Everything that can stand behind an answer and that this user may read now: files, and sheets."""
        sheets = self.sheets.allowed(user) if self.sheets is not None else []
        return self.catalogue.permitted(user.id, user.groups, user.admin) | {s.source for s in sheets}

    def current_classes(self, sources: Iterable[str]) -> set[str]:
        """The data class each of these files and sheets, and what was received, has now; one that is gone has none."""
        wanted = set(sources)
        with self.catalogue.lock:
            entries = [self.catalogue.entries.get(i) for i in wanted]
        sheets = self.sheets.sheets.values() if self.sheets is not None else []
        now = {e.data_class for e in entries if e is not None} | {s.data_class for s in sheets if s.source in wanted}
        return now | ({self.messaging.inbound_class} if self.messaging is not None and RECEIVED in wanted else set())

    def files_behind(self, note: Note) -> set[str]:
        """The files behind a note: what its writing turn had been shown, and the document it names."""
        document = note.content.get("document")
        return {*note.files} | ({self.catalogue.file_id_for(document)} if isinstance(document, str) else set())

    def resolve_document(self, user_id: str, groups: set[str], admin: bool, ref: str) -> str | None:
        """The path of the file a note names (by file id or path), when this user may read it; else None."""
        with self.catalogue.lock:
            for fid in self.catalogue.permitted(user_id, groups, admin):
                entry = self.catalogue.entry(fid)
                if ref in (fid, entry.path):
                    return entry.path
        return None

    def ask(self, user: User, question: str, conversation_id: str) -> TurnResult:
        """Answer the next question of a chat, and keep the turn unless its user ends the chat meanwhile."""
        question = whole_text(question)
        self._check_question(question)
        with self.conversations.asking(user.id, conversation_id) as asking:
            permitted = self.readable_sources(user)
            session = self.session(user, conversation_id)
            result = session.ask(question, self.conversations.context(user.id, conversation_id, permitted))
            shown = {k: v for k, v in asdict(result).items() if k != "answer"}
            # the tools' own replies are the files' content at length: the page does not show them, so they are not kept
            shown["trace"] = [{k: t[k] for k in ("tool", "arguments", "ok")} for t in result.trace]
            self.conversations.record(
                user.id,
                conversation_id,
                question,
                result.answer,
                session.data_classes(),
                session.reply,
                session.files(),
                shown,
                asking,
                session.noted_files,
            )
        if _lost_rights(user, self.settings.users.get(user.id)):  # while the answer was on its way
            self.conversations.end(user.id, conversation_id)
        return result

    def ask_once(self, user: User, question: str) -> TurnResult:
        """Answer one question on its own: no earlier turn is shown to the model, and no chat is kept."""
        question = whole_text(question)
        self._check_question(question)
        conversation_id = f"once-{secrets.token_hex(8)}"
        try:
            return self.session(user, conversation_id).ask(question)
        finally:
            self._conversation_dropped(user.id, conversation_id)

    def _check_question(self, question: str) -> None:
        if not question.strip():
            raise ValueError("the question is empty")
        if len(question) > self.limits.max_question_chars:
            raise ValueError(f"the question is longer than {self.limits.max_question_chars} characters")

    def transcript(self, user: User, conversation_id: str) -> dict[str, Any] | None:
        """One of the user's conversations as they saw it, without the answers whose files they may no longer read."""
        permitted = self.readable_sources(user)
        return self.conversations.transcript(user.id, conversation_id, permitted)

    def audit_view(self, user: User, n: int = 30) -> list[dict]:
        """The newest audit entries: everyone's for an admin, a user's own otherwise.

        A user who may no longer read a file or sheet behind an entry sees that they asked, not what it said.
        """
        if user.admin:
            return self.audit.tail(n)
        permitted = self.readable_sources(user)
        out = []
        for e in self.audit.tail(n, user.id):
            r = e["record"]
            if not set(r.get("files_behind", r.get("files_read", []))) <= permitted:
                e = e | {"record": {k: r[k] for k in ("user", "question", "tool") if k in r} | {"hidden": True}}
            out.append(e)
        return out

    # ---------- uploads ----------
    def upload(
        self, user: User, filename: str, data: bytes, share_groups: list[str], data_class: str
    ) -> tuple[CatalogueEntry | None, str | None]:
        """Store a file under the user's uploads. (entry, None), or (None, why) when it cannot be read.

        A file of the same name is replaced only once the new one has been read in full.
        """
        self._check_size(data)
        safe = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not safe or safe.startswith(".") or any(_unprintable(c) for c in safe):
            raise ValueError("bad file name")
        if len(safe.encode()) > MAX_FILENAME_BYTES:
            raise ValueError(f"the file name is longer than {MAX_FILENAME_BYTES} bytes")
        access = FileAccess(user.id, self._readers(user.id, user.groups, share_groups), data_class)
        return self._store(user, f"{UPLOADS}/{user.id}/{safe}", data, access)

    def replace_file(self, user: User, file_id: str, data: bytes) -> tuple[CatalogueEntry | None, str | None]:
        """Put new content in an uploaded file, keeping its name, its readers and its data class."""
        self._check_size(data)
        return self._store(user, self._own_upload(user, file_id).path, data, None)

    def delete_file(self, user: User, file_id: str) -> CatalogueEntry:
        """Delete an uploaded file for everyone. Only its owner or an admin may; shipped files are never deleted."""
        with self._lock, state_lock(self.state_dir):
            path = self._own_upload(user, file_id).path
            rule = self.manifest.access_for(path)
            self._save_rule(path, None)
            try:
                e = self.catalogue.remove(file_id)
            except BaseException:
                self._save_rule(path, rule)
                raise
        self.audit.append("file_deleted", {"user": user.id, "path": e.path, "version": e.version, "owner": e.owner})
        return e

    def set_file_access(self, user: User, file_id: str, share_groups: list[str], data_class: str) -> CatalogueEntry:
        """Change an uploaded file's data class and the groups it is shared with (all of them: the list replaces)."""
        with self._lock:
            e = self._own_upload(user, file_id)
            # an owner shares with their own groups; an admin may keep or add any group a user of this config has
            owner = self.settings.users.get(e.owner)
            groups = user.groups | (owner.groups if owner else set())
            if user.admin:
                groups = groups.union(*(u.groups for u in self.settings.users.values()))
            before = {"readers": list(e.readers), "data_class": e.data_class}
            access = FileAccess(e.owner, self._readers(e.owner, groups, share_groups), data_class)
            self._save_rule(e.path, access)
            e = self.catalogue.apply_rule(file_id)
        self.audit.append(
            "file_access_changed",
            {"user": user.id, "path": e.path, "before": before, "readers": e.readers, "data_class": e.data_class},
        )
        return e

    def may_change(self, user: User, entry: CatalogueEntry) -> bool:
        """An upload is changed or deleted by its owner or an admin; the company's shipped files by nobody."""
        return self.catalogue.is_upload(entry.path) and (user.admin or entry.owner == user.id)

    def _own_upload(self, user: User, file_id: str) -> CatalogueEntry:
        """The upload, when this user may change it. A file they cannot even read does not exist for them."""
        entry = next(iter(self.catalogue.entries_for([file_id])), None)
        if entry is None or not (
            self.catalogue.can_read(file_id, user.id, user.groups, user.admin) or self.may_change(user, entry)
        ):
            raise LookupError("no such file")
        if not self.may_change(user, entry):
            raise NotAllowedError("only the owner of an uploaded file, or an admin, can change it")
        return entry

    @staticmethod
    def _readers(owner: str, groups: set[str], share_groups: list[str]) -> list[str]:
        unknown = sorted(set(share_groups) - groups)
        if unknown:
            raise ValueError(f"cannot share with group(s) you are not in: {', '.join(unknown)}")
        return [owner, *(f"group:{g}" for g in dict.fromkeys(share_groups))]

    def _check_size(self, data: bytes) -> None:
        if len(data) > self.limits.max_upload_bytes:
            raise ValueError(f"file is larger than {self.limits.max_upload_bytes} bytes")

    def _store(
        self, user: User, rel: str, data: bytes, access: FileAccess | None
    ) -> tuple[CatalogueEntry | None, str | None]:
        """Read an upload, then put it in place of whatever is there; `access` None keeps the current access."""
        record: dict[str, Any] = {"user": user.id, "path": rel}
        try:
            # a backup gets the file and its rule together, or neither
            with self.catalogue.receive(rel, data) as (pf, incoming), self._lock, state_lock(self.state_dir):
                previous = next(iter(self.catalogue.entries_for([pf.file_id])), None)
                if access is None and previous is None:
                    raise LookupError("no such file")  # deleted while its replacement was read
                record["replaces"] = previous.version if previous else None
                entry = self._swap(rel, pf, incoming, access)
        except UnreadableFile as exc:
            self.catalogue.note_refused(rel, str(exc))
            self.audit.append("file_ingested", {**record, "ok": False, "failure": str(exc)})
            return None, str(exc)
        self.audit.append("file_ingested", {**record, "ok": True, "failure": None, "version": entry.version})
        return entry, None

    def _swap(self, rel: str, pf: ParsedFile, incoming: Path, access: FileAccess | None) -> CatalogueEntry:
        """Put new content in place under `access` (None: the rule it has).

        The content and its rule are two writes, and a crash or a full disk can come between them. So the rule saved
        first is one that suits the old content and the new: no wider than either access. Only then does the content
        change, and only then is the rule widened to `access`.
        """
        old = self.manifest.access_for(rel)
        access = access or old
        if old and access:
            first: FileAccess | None = strictest([old, access])
            if first == FileAccess(access.owner, sorted(access.readers), access.data_class):
                first = access  # the same rule with its readers in another order: one save is enough
        else:  # a stored file without a rule is for admins only, and stays so until the new content is in place
            first = None if self.catalogue.is_stored(rel) else access
        self._save_rule(rel, first)
        try:
            entry = self.catalogue.place(rel, pf, incoming)
        except BaseException:
            if incoming.exists():  # the old content is still in place, so its own rule is the right one
                self._save_rule(rel, old)
            raise
        if first != access:
            self._save_rule(rel, access)
            entry = self.catalogue.apply_rule(entry.file_id)
        return entry

    def _save_rule(self, rel: str, access: FileAccess | None) -> None:
        """Change an upload's access rule (None: no rule) on disk and in memory; when it cannot be saved, in neither."""
        before = self.manifest.access_for(rel)
        self.manifest.set(rel, access)
        try:
            self._save_permissions()
        except BaseException:
            self.manifest.set(rel, before)
            raise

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

    def _change(self, change: Callable[[FormulaRegistry, KernelStore], T]) -> T:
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
        f = spec.build(namespace, author)
        try:
            validate_working(f)
        except FormulaError as exc:
            raise SeedError(f"{where} ({spec.name}): field {f.kind}: {exc}") from None
        out.append(f.to_dict())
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


def _check_secrets(provider: providers.Provider) -> None:
    missing = provider.missing()
    if missing:
        raise Refusal(UNSUPPORTED, f"environment variable(s) not set: {', '.join(missing)}")


def build_messaging(
    spec: MessagingSpec | None, users: Iterable[str], client: httpx.Client | None = None
) -> MessagingDoor | None:
    """The messaging door a config describes; ConfigError names whatever is missing or wrong."""
    if spec is None:
        return None
    provider = providers.build_provider(providers.MESSAGING, MESSAGING, spec.provider, spec.settings, client)
    known, destinations, senders = set(users), [], {}
    try:
        for d in spec.destinations:
            destinations.append(Destination(d.name, provider.address(d.address), frozenset(d.groups)))
        for s in spec.senders:
            address = provider.address(s.address)
            if s.user not in known:
                raise ValueError(f"sender {s.address} belongs to unknown user {s.user!r}")
            if address in senders:
                raise ValueError(f"sender {s.address} is listed twice")
            senders[address] = s.user
    except ValueError as exc:
        raise ConfigError(f"{MESSAGING}: {exc}") from None
    if len({d.name for d in destinations}) != len(destinations):
        raise ConfigError(f"{MESSAGING}: a destination name appears twice")
    return MessagingDoor(
        provider, destinations, senders, spec.consent, frozenset(spec.data_classes), spec.inbound_data_class
    )


def build_sheets(spec: SpreadsheetSpec | None, client: httpx.Client | None = None) -> SheetDoor | None:
    """The spreadsheet door a config describes; ConfigError names whatever is missing or wrong."""
    if spec is None:
        return None
    provider = providers.build_provider(providers.SPREADSHEET, SPREADSHEET, spec.provider, spec.settings, client)
    sheets = []
    for s in spec.sheets:
        try:
            provider.check_target(s.target)
        except ValueError as exc:
            raise ConfigError(f"{SPREADSHEET}: sheet {s.name}: {exc}") from None
        columns = tuple(Column(c.name, c.type) for c in s.columns)
        sheets.append(Sheet(s.name, s.target, columns, frozenset(s.groups), s.data_class))
    return SheetDoor(provider, sheets, spec.consent, frozenset(spec.data_classes))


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


def added_people(state_dir: Path) -> set[str]:
    """The ids of the people an admin added at run time, disabled ones too."""
    return {p.id for p in read_saved(state_dir).values() if p.added}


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
            device_key_env=u.device_key_env,
            more_tokens=tuple((t.sha256, parse_expiry(t.expires) if t.expires else None) for t in u.tokens),
        )
        for u in cfg.users
    }
    for u in cfg.users:
        check_device_key(u)
    people = {*users, *added_people(state_dir)}
    messaging, sheets = build_messaging(cfg.messaging, people, client), build_sheets(cfg.spreadsheet, client)
    owners = unknown_owners(data_dir, people)
    if owners:
        raise ConfigError(f"{data_dir / 'permissions.json'} names owners that are not users: {owners}")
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
        Budgets(b.max_rounds, b.max_tokens, b.max_seconds, b.worker_rounds, b.max_workers, b.correction_rounds),
        Limits(  # by keyword, so a field added to Limits can never shift another's value
            max_question_chars=lim.max_question_chars,
            rate_limit_per_minute=lim.rate_limit_per_minute,
            max_upload_bytes=lim.max_upload_bytes,
            max_history_turns=lim.max_history_turns,
            max_conversations_per_user=lim.max_conversations_per_user,
            conversation_ttl_seconds=lim.conversation_ttl_seconds,
            max_saved_turns=lim.max_saved_turns,
            notebook_max_records=lim.notebook_max_records,
            notebook_max_bytes=lim.notebook_max_bytes,
            max_cells=lim.max_cells,
            max_pdf_pages=lim.max_pdf_pages,
            max_unzipped_bytes=lim.max_unzipped_bytes,
            memory_max_items=lim.memory_max_items,
            memory_max_chars=lim.memory_max_chars,
            max_open_actions=lim.max_open_actions,
            approval_ttl_seconds=lim.approval_ttl_seconds,
            actions_kept_seconds=lim.actions_kept_seconds,
            messages_kept=lim.messages_kept,
            calc_time_limit_seconds=lim.calc_time_limit_seconds,
            calc_memory_mb=lim.calc_memory_mb,
        ),
    )
    s = cfg.schedule
    h.connect(messaging, sheets, ScheduleRules(s.poll_seconds, s.max_attempts, s.retry_seconds, s.max_late_seconds))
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
