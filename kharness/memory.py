"""Conversation memory: what the model keeps for later turns of one chat, and what it may be used for.

It follows the notebook's contract (kharness/notebook.py): the model decides what to keep, code checks every write, and
the turn, the user and the chat come from the session, never from the model. It adds, on every item:

- where it comes from (``provenance``): the user said it, it rests on a file read in this turn, or the model concluded
  it. ``from_source`` needs a verified pointer in the text; the other two may carry none;
- how long it is kept (``retention``): until the chat ends, or until a date;
- its taint: the data classes and the files its writing turn had been shown. A later turn that loads the item takes
  them on, so what was read under protection stays under it, and an item whose files its user may no longer read, or
  whose classes no model here may receive, is left out.

A memory is never a source. A figure is kept only with the pointer of the file it was read from, and is shown again
only while that file still says so; the figure is then cited to the file. ``[[memory:...]]`` verifies nothing.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contract import DENIED, INVALID, Refusal
from .state import read_state, write_state

KIND = "memory"
USER_STATED, FROM_SOURCE, MODEL_INFERENCE = "user_stated", "from_source", "model_inference"
PROVENANCE = (USER_STATED, FROM_SOURCE, MODEL_INFERENCE)
CHAT, UNTIL = "chat", "until"
RETENTION = (CHAT, UNTIL)
MAX_TEXT_CHARS = 2000
ID_CHARS = 12


@dataclass(frozen=True)
class MemoryItem:
    id: str
    text: str
    provenance: str
    retention: str
    until: float | None  # when it goes, for retention "until"
    turn: str
    created: float
    data_classes: list[str]
    files: list[str]  # what its writing turn rested on; whoever may not read them all is not shown the item
    noted: list[str]  # files behind the notes that turn was shown: they count for the data class only

    def view(self) -> dict[str, Any]:
        kept = {"until": datetime.fromtimestamp(self.until, UTC).isoformat()} if self.until else {}
        return {
            "id": self.id,
            "text": self.text,
            "provenance": self.provenance,
            "retention": self.retention,
            **kept,
            "turn": self.turn,
            "taint": self.data_classes,
        }

    @classmethod
    def from_dict(cls, d: Any) -> MemoryItem:
        item = cls(**{k: d[k] for k in cls.__dataclass_fields__})
        if item.provenance not in PROVENANCE or item.retention not in RETENTION:
            raise ValueError(f"bad memory item {item.id!r}")
        return item


class ConversationMemory:
    """The memory of every chat, one state file for each; it goes when its chat goes."""

    def __init__(
        self,
        root: Path,
        max_items: int,
        max_chars: int,
        now: Callable[[], datetime],
        on_reset: Callable[[Path, Path, str], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.max_items = max_items
        self.max_chars = max_chars
        self.now = now
        self.on_reset = on_reset
        self._lock = threading.RLock()

    def _path(self, user: str, conversation: str | None) -> Path:
        if conversation is None:
            raise Refusal(DENIED, "this turn belongs to no chat, so it has no memory")
        key = json.dumps([user, conversation]).encode()
        return self.root / f"{hashlib.sha256(key).hexdigest()}.json"

    def items(self, user: str, conversation: str | None) -> list[MemoryItem]:
        """The items still kept, oldest first. One past its date is dropped from the disk as well."""
        with self._lock:
            path = self._path(user, conversation)
            found = read_state(path, KIND, _parse, self.on_reset) or []
            now = self.now().timestamp()
            kept = [i for i in found if i.until is None or now < i.until]
            if len(kept) < len(found):
                write_state(path, KIND, [asdict(i) for i in kept])
        return kept

    def write(
        self,
        user: str,
        conversation: str | None,
        text: str,
        provenance: str,
        cites: bool,
        retention: str,
        until: str | None,
        turn: str,
        data_classes: Iterable[str],
        files: Iterable[str],
        noted: Iterable[str],
    ) -> MemoryItem:
        """Keep one item. `cites`: its text carries the pointer of a file this turn read, already verified."""
        text = text.strip()
        if not text or len(text) > MAX_TEXT_CHARS:
            raise Refusal(INVALID, f"text must hold 1 to {MAX_TEXT_CHARS} characters")
        if cites != (provenance == FROM_SOURCE):
            raise Refusal(
                INVALID,
                f"provenance {FROM_SOURCE} goes with a [[src:POINTER]] tag in the text, and only with one",
            )
        now = self.now().timestamp()
        item = MemoryItem(
            id="mem_" + uuid.uuid4().hex[:ID_CHARS],
            text=text,
            provenance=provenance,
            retention=retention,
            until=self._end(retention, until, now),
            turn=turn,
            created=now,
            data_classes=sorted(set(data_classes)),
            files=sorted(set(files)),
            noted=sorted(set(noted)),
        )
        with self._lock:
            items = [*self.items(user, conversation), item]
            if len(items) > self.max_items:
                raise Refusal(DENIED, f"this chat's memory is full ({self.max_items} items)")
            if sum(len(i.text) for i in items) > self.max_chars:
                raise Refusal(DENIED, f"this chat's memory would be over its {self.max_chars} characters")
            write_state(self._path(user, conversation), KIND, [asdict(i) for i in items])
        return item

    @staticmethod
    def _end(retention: str, until: str | None, now: float) -> float | None:
        if (retention == UNTIL) != (until is not None):
            raise Refusal(INVALID, f"give until with retention {UNTIL}, and only then")
        if until is None:
            return None
        end = when(until, "until")
        if end <= now:
            raise Refusal(INVALID, "until is in the past")
        return end

    def end_chat(self, user: str, conversation: str) -> bool:
        """Drop one chat's memory. True when there was some."""
        with self._lock:
            path = self._path(user, conversation)
            existed = path.exists()
            path.unlink(missing_ok=True)
            return existed

    def end_other_chats(self, kept: Iterable[tuple[str, str]]) -> int:
        """Drop the memory of every chat but these, given as (user, conversation). Returns how many had some."""
        with self._lock:
            keep = {self._path(user, conversation) for user, conversation in kept}
            gone = sorted(set(self.root.glob("*.json")) - keep)
            for path in gone:
                path.unlink()
            return len(gone)


def when(text: str, name: str) -> float:
    """A date and time a model gave, as seconds. Raises Refusal: it is none, or it has no offset."""
    try:
        at = datetime.fromisoformat(text)
        if at.tzinfo is None:
            raise Refusal(INVALID, f"{name} needs an offset from UTC, as in 2030-01-31T09:00:00+00:00")
        return at.astimezone(UTC).timestamp()  # what is kept is always a date that can be shown again
    except (ValueError, OverflowError):
        raise Refusal(INVALID, f"{name} must be an ISO 8601 date and time; got {text!r}") from None


def _parse(items: Any) -> list[MemoryItem]:
    if not isinstance(items, list):
        raise ValueError("a chat's memory must be a list of items")
    return [MemoryItem.from_dict(i) for i in items]
