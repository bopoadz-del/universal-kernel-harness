"""The model's notebook: short records the model keeps across chats (permanent) and within one chat (chat).

The model writes only through four tools (save_note, update_note, delete_note, list_notes). Code never decides what to
save: it checks every write and refuses with a plain reason. What it checks:

- the scope is ``permanent`` (one document per project and user) or ``chat`` (one document per conversation);
- the record type is one of ``NOTE_TYPES`` and its content has exactly that type's fields (``NOTE_FIELDS``);
- the types in ``NO_FIGURES`` hold no digit in any field except a ``document`` field, which must name a file the user
  can read (it is an identifier, like a pointer, and is stored as the file's path);
- a ``user_choice`` holds only figures this chat showed: every figure in ``chosen`` and in each ``over`` value
  must be a figure stated in the user's own messages of this chat or in an answer this chat already showed after its
  exit check (``shown``), compared with the exit check's own matcher (exitchecks.in_question), so a model cannot mint
  a figure and pass it off as the user's;
- the scope's live records stay within ``max_records`` and their serialised size within ``max_bytes``;
- the turn id, user, project and conversation come from the session, never from the model's arguments.

Records are soft-deleted: a deleted record stays in its document (marked ``deleted``) but never reaches a model again.
The oldest deleted records are purged once the document holds more than ``max_records`` of them.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .exitchecks import find_figures, in_question
from .state import read_state, write_state

PERMANENT = "permanent"
CHAT = "chat"
SCOPES = (PERMANENT, CHAT)
KIND = "notebook"

TEXT = "text"  # a non-empty string
DOCUMENT = "document"  # a file the user can read, by file id or path
CHOICES = "choices"  # a non-empty list of {"value", "source"} objects

# Each record type and the fields its content must hold (all required, no others).
NOTE_FIELDS: dict[str, dict[str, str]] = {
    "user_correction": {"correction": TEXT},
    "preference": {"preference": TEXT},
    "verified_fact": {"fact": TEXT, "document": DOCUMENT},
    "source_note": {"figure_kind": TEXT, "document": DOCUMENT, "location": TEXT},
    "user_choice": {"subject": TEXT, "chosen": TEXT, "chosen_source": TEXT, "over": CHOICES},
}
NOTE_TYPES = tuple(NOTE_FIELDS)
# Types that record words, never figures: no digit may appear outside a document field.
NO_FIGURES = frozenset({"user_correction", "verified_fact", "source_note"})
# The one type whose figure an answer may cite: the user's own choice ([[note:ID]], see exitchecks).
USER_CHOICE = "user_choice"
MAX_FIELD_CHARS = 1000


class NotebookError(Exception):
    """A notebook write that was refused; the message is the plain reason given back to the model."""


@dataclass
class Note:
    id: str
    scope: str
    type: str
    content: dict[str, Any]
    created_turn: str
    updated_turn: str
    deleted: bool = False
    # the data classes the session held when the note was written: a model that sees the note must be allowed them
    data_classes: list[str] = field(default_factory=list)
    # the files that session had been shown: the class each has now counts too
    files: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        """The record as a model or the user sees it."""
        return {
            "id": self.id,
            "scope": self.scope,
            "type": self.type,
            "content": self.content,
            "created_turn": self.created_turn,
            "updated_turn": self.updated_turn,
        }

    @classmethod
    def from_dict(cls, d: Any) -> Note:
        if not isinstance(d, dict):
            raise ValueError("a note must be an object")
        note = cls(
            id=d["id"],
            scope=d["scope"],
            type=d["type"],
            content=d["content"],
            created_turn=d["created_turn"],
            updated_turn=d["updated_turn"],
            deleted=d["deleted"],
            data_classes=d["data_classes"],
            files=d.get("files", []),  # absent from a note saved by an earlier release
        )
        if note.scope not in SCOPES or note.type not in NOTE_TYPES or not isinstance(note.content, dict):
            raise ValueError(f"bad note record {note.id!r}")
        if not isinstance(note.deleted, bool) or not all(isinstance(v, list) for v in (note.data_classes, note.files)):
            raise ValueError(f"bad note record {note.id!r}")
        return note


def _has_digit(text: str) -> bool:
    return any(ch.isdigit() for ch in text)


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NotebookError(f"{where} must be a non-empty text")
    if len(value) > MAX_FIELD_CHARS:
        raise NotebookError(f"{where} is longer than {MAX_FIELD_CHARS} characters")
    return value.strip()


def unshown_figures(text: str, shown: Sequence[str]) -> list[str]:
    """The figures in ``text`` that none of the ``shown`` texts states (the exit check's question-figure matcher)."""
    stated = [f for t in shown for f in find_figures(t)]
    return [f.text for f in find_figures(text) if not in_question(f, stated)]


def check_choice(content: dict[str, Any], shown: Sequence[str]) -> None:
    """A user_choice records the user's own figure: it must state one, and every figure in it must be one this chat
    showed (the user's messages, or answers already shown after their exit check). Raises NotebookError otherwise."""
    if not find_figures(content["chosen"]):
        raise NotebookError("a user_choice records the figure the user chose: chosen must state that figure")
    texts = [("chosen", content["chosen"])] + [(f"over[{i}].value", o["value"]) for i, o in enumerate(content["over"])]
    for where, text in texts:
        missing = unshown_figures(text, shown)
        if missing:
            raise NotebookError(
                f"{where} holds {', '.join(missing)}, which neither the user nor an answer in this chat stated; "
                "a user_choice records only figures the user has seen or said"
            )


def check_content(
    note_type: str,
    content: Any,
    resolve_document: Callable[[str], str | None],
    shown: Sequence[str] = (),
) -> dict[str, Any]:
    """The content, checked against its type's fields; a document field is replaced by the file's path.

    ``shown`` is what this chat has shown so far (the user's messages and its checked answers); a user_choice may hold
    only figures stated there. Raises NotebookError with the reason when anything is wrong.
    """
    if note_type not in NOTE_FIELDS:
        raise NotebookError(f"type must be one of {', '.join(NOTE_TYPES)}; got {note_type!r}")
    if not isinstance(content, dict):
        raise NotebookError("content must be an object")
    fields = NOTE_FIELDS[note_type]
    missing = [f for f in fields if f not in content]
    extra = sorted(set(content) - set(fields))
    if missing or extra:
        parts = [f"missing {', '.join(missing)}" if missing else "", f"unknown {', '.join(extra)}" if extra else ""]
        raise NotebookError(
            f"a {note_type} holds exactly these fields: {', '.join(fields)} ({'; '.join(p for p in parts if p)})"
        )
    out: dict[str, Any] = {}
    for name, kind in fields.items():
        value = content[name]
        if kind == DOCUMENT:
            ref = _text(value, name)
            path = resolve_document(ref)
            if path is None:
                raise NotebookError(f"{name} {ref!r} is not a file you can read; name a file id or path from the files")
            out[name] = path
            continue
        if kind == CHOICES:
            if not isinstance(value, list) or not value:
                raise NotebookError(f"{name} must be a non-empty list of {{value, source}} objects")
            items = []
            for i, item in enumerate(value):
                if not isinstance(item, dict) or set(item) != {"value", "source"}:
                    raise NotebookError(f"{name}[{i}] must be an object with exactly value and source")
                value_text = _text(item["value"], f"{name}[{i}].value")
                items.append({"value": value_text, "source": _text(item["source"], f"{name}[{i}].source")})
            out[name] = items
            continue
        out[name] = _text(value, name)
    if note_type in NO_FIGURES:
        with_digits = [n for n, kind in fields.items() if kind != DOCUMENT and _has_digit(out[n])]
        if with_digits:
            raise NotebookError(
                f"a {note_type} records where or what, never a figure: remove the digits from {', '.join(with_digits)}"
            )
    if note_type == USER_CHOICE:
        check_choice(out, shown)
    return out


def _key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:40]


class Notebook:
    """The notebooks of one project (a deployment), stored as JSON state files under ``root``."""

    def __init__(
        self,
        root: Path,
        project: str,
        max_records: int = 200,
        max_bytes: int = 32 * 1024,
        on_reset: Callable[[Path, Path, str], None] | None = None,
    ) -> None:
        if max_records < 1 or max_bytes < 1:
            raise ValueError("notebook limits must be positive")
        self.root = Path(root)
        self.project = project
        self.max_records = max_records
        self.max_bytes = max_bytes
        self.on_reset = on_reset
        self._lock = threading.RLock()

    # ---------- documents ----------
    def _path(self, scope: str, user: str, conversation: str | None) -> Path:
        if scope == PERMANENT:
            return self.root / PERMANENT / f"{_key(self.project, user)}.json"
        if conversation is None:
            raise NotebookError("this turn belongs to no chat, so it has no chat notebook")
        return self.root / CHAT / f"{_key(self.project, user, conversation)}.json"

    def _load(self, scope: str, user: str, conversation: str | None) -> list[Note]:
        path = self._path(scope, user, conversation)
        doc = read_state(path, KIND, _parse_document, self.on_reset)
        if doc is None:
            return []
        if doc["project"] != self.project or doc["user"] != user:
            # the file name is a hash of (project, user), so this is a file that was copied or edited by hand:
            # never serve one project's or user's notes as another's
            raise NotebookError(f"the notebook file {path.name} belongs to another project or user; it is not read")
        return doc["records"]

    def _store(self, scope: str, user: str, conversation: str | None, notes: list[Note]) -> None:
        items = {
            "project": self.project,
            "user": user,
            "conversation": conversation if scope == CHAT else None,
            "records": [asdict(n) for n in notes],
        }
        write_state(self._path(scope, user, conversation), KIND, items)

    def _check_scope(self, scope: Any) -> str:
        if scope not in SCOPES:
            raise NotebookError(f"scope must be {PERMANENT} or {CHAT}; got {scope!r}")
        return str(scope)

    def _check_limits(self, notes: list[Note], scope: str) -> None:
        live = [n.view() for n in notes if not n.deleted]
        if len(live) > self.max_records:
            raise NotebookError(
                f"the {scope} notebook is full ({self.max_records} records); delete or update a note first"
            )
        size = len(json.dumps(live, ensure_ascii=False).encode())
        if size > self.max_bytes:
            raise NotebookError(
                f"the {scope} notebook would hold {size} bytes, over its {self.max_bytes}-byte limit; "
                "shorten or delete a note first"
            )

    def _purge(self, notes: list[Note]) -> list[Note]:
        deleted = [n for n in notes if n.deleted]
        drop = {n.id for n in deleted[: max(0, len(deleted) - self.max_records)]}
        return [n for n in notes if n.id not in drop]

    # ---------- the four operations ----------
    def save(
        self,
        user: str,
        conversation: str | None,
        scope: Any,
        note_type: Any,
        content: Any,
        turn: str,
        classes: Iterable[str],
        resolve_document: Callable[[str], str | None],
        shown: Sequence[str] = (),
        files: Iterable[str] = (),
    ) -> Note:
        scope = self._check_scope(scope)
        checked = check_content(str(note_type), content, resolve_document, shown)
        note = Note(
            id="note_" + uuid.uuid4().hex[:12],
            scope=scope,
            type=str(note_type),
            content=checked,
            created_turn=turn,
            updated_turn=turn,
            data_classes=sorted(set(classes)),
            files=sorted(set(files)),
        )
        with self._lock:
            notes = [*self._load(scope, user, conversation), note]
            self._check_limits(notes, scope)
            self._store(scope, user, conversation, self._purge(notes))
        return note

    def update(
        self,
        user: str,
        conversation: str | None,
        scope: Any,
        note_id: str,
        note_type: Any,
        content: Any,
        turn: str,
        classes: Iterable[str],
        resolve_document: Callable[[str], str | None],
        shown: Sequence[str] = (),
        files: Iterable[str] = (),
    ) -> Note:
        """Replace a live note's type and content in full; it keeps its id and created turn."""
        scope = self._check_scope(scope)
        checked = check_content(str(note_type), content, resolve_document, shown)
        with self._lock:
            notes = self._load(scope, user, conversation)
            old = self._live(notes, note_id, scope)
            new = Note(
                id=old.id,
                scope=scope,
                type=str(note_type),
                content=checked,
                created_turn=old.created_turn,
                updated_turn=turn,
                data_classes=sorted(set(classes) | set(old.data_classes)),
                files=sorted(set(files) | set(old.files)),
            )
            notes = [new if n.id == note_id else n for n in notes]
            self._check_limits(notes, scope)
            self._store(scope, user, conversation, notes)
        return new

    def delete(self, user: str, conversation: str | None, scope: Any, note_id: str, turn: str) -> Note:
        scope = self._check_scope(scope)
        with self._lock:
            notes = self._load(scope, user, conversation)
            old = self._live(notes, note_id, scope)
            gone = Note(**{**asdict(old), "deleted": True, "updated_turn": turn})
            notes = [gone if n.id == note_id else n for n in notes]
            self._store(scope, user, conversation, self._purge(notes))
        return gone

    def notes(self, user: str, conversation: str | None, scopes: Iterable[str] = SCOPES) -> list[Note]:
        """The live notes of the given scopes, permanent first, oldest first. A chat scope with no chat is empty."""
        out: list[Note] = []
        with self._lock:
            for scope in scopes:
                if scope == CHAT and conversation is None:
                    continue
                out += [n for n in self._load(scope, user, conversation) if not n.deleted]
        return out

    @staticmethod
    def _live(notes: list[Note], note_id: str, scope: str) -> Note:
        for n in notes:
            if n.id == note_id and not n.deleted:
                return n
        raise NotebookError(f"there is no live note {note_id!r} in the {scope} notebook")

    # ---------- the project is the deployment's name: a rename leaves the old notebooks under the old name ----------
    def foreign_projects(self) -> dict[str, int]:
        """Permanent notebooks stored under another project name (an earlier enterprise name), counted by name."""
        counts: dict[str, int] = {}
        with self._lock:
            for path in sorted((self.root / PERMANENT).glob("*.json")):
                doc = read_state(path, KIND, _parse_document, self.on_reset)
                if doc is not None and doc["project"] != self.project:
                    counts[doc["project"]] = counts.get(doc["project"], 0) + 1
        return counts

    def rekey(self, old_project: str) -> int:
        """Move every permanent notebook of ``old_project`` to this project (the current name). Returns how many.

        Refuses when a user already has a notebook under both names, so nothing is overwritten or merged silently.
        """
        if old_project == self.project:
            raise NotebookError("the old project name is the current one; nothing to move")
        with self._lock:
            moves: list[tuple[Path, str, list[Note]]] = []
            for path in sorted((self.root / PERMANENT).glob("*.json")):
                doc = read_state(path, KIND, _parse_document, self.on_reset)
                if doc is not None and doc["project"] == old_project:
                    moves.append((path, doc["user"], doc["records"]))
            clashes = [user for _, user, _ in moves if self._path(PERMANENT, user, None).exists()]
            if clashes:
                raise NotebookError(
                    f"{len(clashes)} user(s) already have a notebook under {self.project!r}; nothing was moved"
                )
            for path, user, records in moves:
                self._store(PERMANENT, user, None, records)
                path.unlink()
            return len(moves)

    # ---------- the chat scope ends with its chat ----------
    def end_chat(self, user: str, conversation: str) -> bool:
        """Clear one chat's notebook. True when there was one."""
        with self._lock:
            path = self._path(CHAT, user, conversation)
            existed = path.exists()
            path.unlink(missing_ok=True)
            return existed

    def end_other_chats(self, kept: Iterable[tuple[str, str]]) -> int:
        """Clear every chat notebook but those of the `kept` conversations, given as (user, conversation)."""
        with self._lock:
            keep = {self._path(CHAT, user, conversation) for user, conversation in kept}
            files = sorted(set((self.root / CHAT).glob("*.json")) - keep)
            for path in files:
                path.unlink()
            return len(files)


def render(notes: list[Note], withheld: int = 0) -> str:
    """The compact list a model sees at the start of a turn, labelled "Your notebook"."""
    left_out = f"\n{withheld} more note(s) are left out: no model here may receive them." if withheld else ""
    if not notes:
        return "Your notebook: no notes yet." if not withheld else "Your notebook:" + left_out
    lines = [json.dumps(n.view(), ensure_ascii=False, separators=(",", ":")) for n in notes]
    return "Your notebook (one record per line; context, not evidence):\n" + "\n".join(lines) + left_out


def _parse_document(items: Any) -> dict[str, Any]:
    if not isinstance(items, dict):
        raise ValueError("a notebook must be an object")
    project, user, records = items["project"], items["user"], items["records"]
    if not isinstance(project, str) or not isinstance(user, str) or not isinstance(records, list):
        raise ValueError("a notebook needs a project, a user and a list of records")
    return {"project": project, "user": user, "records": [Note.from_dict(r) for r in records]}
