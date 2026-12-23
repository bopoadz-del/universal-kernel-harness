"""Conversations kept on disk, bounded: turns a model is shown, turns and conversations a user keeps, and an idle TTL.

Each turn keeps the data classes and the files of everything it read. A later turn in the same conversation replays
that turn's text to a model, so it inherits both: restricted text read in turn 1 is only ever sent, in turn 2, to a
model allowed restricted data, also when the file became restricted after turn 1 (the session looks up the class each
file has now), and an answer is neither replayed nor shown once its user may no longer read a file behind it.

A conversation is one file of JSON lines: a header naming its user and conversation, then a line for each turn, added
as the turn ends. A line cut short by a crash is skipped, never the conversation. The file's time is its last use.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Set
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from .state import atomic_write_text
from .types import Message

log = logging.getLogger("kharness.history")
SCHEMA_VERSION = 1
TITLE_CHARS = 80
CHATS = "conversations"  # their folder in the state directory


def _json_line(d: dict) -> str:
    """One line of JSON; half a character (a lone surrogate), which no answer could be sent with, becomes "?"."""
    return json.dumps(d, ensure_ascii=False).encode("utf-8", errors="replace").decode("utf-8") + "\n"


@dataclass(frozen=True)
class Turn:
    question: str
    answer: str
    data_classes: frozenset[str]
    files: frozenset[str] = frozenset()  # the ids of every file whose content stands behind the answer
    # the files behind the notes the turn was shown: they count for the data class only, and hide nothing
    noted: frozenset[str] = frozenset()
    at: float = 0.0
    # what the provider that wrote the answer wants back when the turn is replayed to it (see types.Message.replay)
    provider: str | None = None
    replay: dict[str, Any] | None = None
    shown: dict[str, Any] = field(default_factory=dict)  # what the user saw beside the answer: its sources and so on

    def reply(self) -> Message:
        """The answer as the user was shown it, after the exit check, never the model's unchecked text."""
        return Message("assistant", self.answer, provider=self.provider, replay=self.replay)

    def to_line(self) -> str:
        return _json_line(vars(self) | {k: sorted(getattr(self, k)) for k in _SETS})

    @staticmethod
    def from_line(line: str) -> Turn:
        d = json.loads(line)
        known: dict[str, Any] = {k: d[k] for k in Turn.__dataclass_fields__ if k in d}
        known.update((k, frozenset(d[k])) for k in _SETS)
        return Turn(**known)


_SETS = ("data_classes", "files", "noted")


class Context(NamedTuple):
    """What a model is shown of a conversation, and what stands behind it."""

    messages: list[Message]
    data_classes: set[str]  # as they were when each turn read its files
    files: set[str]
    noted: set[str]


@dataclass(eq=False)
class Asking:
    """A question being answered, from before its history is read until its turn is recorded."""

    ended: bool = False  # its user ended the conversation meanwhile


@dataclass
class _Chat:
    path: Path
    title: str
    seen: float
    turns: int


class ConversationStore:
    """Per-user conversations with LRU eviction and an idle time-to-live.

    - a model is shown the last ``max_turns`` turns of a conversation (a turn is one question and its answer),
    - its user can read back the last ``max_saved_turns``; older turns drop,
    - each user keeps at most ``max_conversations`` conversations (the least recently used one is evicted),
    - a conversation idle for longer than ``ttl_seconds`` is dropped the next time the store is touched,
    - ``end`` drops a conversation when its user ends it, and a turn still being answered then is not kept.

    ``on_drop(user_id, conversation_id)`` is called for every conversation that ends (expired, evicted or ended), so
    what lives only as long as the conversation (its chat notebook) goes with it.
    """

    def __init__(
        self,
        folder: Path,
        max_turns: int = 5,
        max_conversations: int = 50,
        ttl_seconds: float = 30 * 86_400.0,
        max_saved_turns: int = 200,
        clock: Callable[[], float] = time.time,
        on_drop: Callable[[str, str], None] | None = None,
    ) -> None:
        if max_turns < 1 or max_conversations < 1 or ttl_seconds <= 0 or max_saved_turns < max_turns:
            raise ValueError(
                "conversation limits must be positive, and a user keeps at least the turns a model is shown"
            )
        self.folder = Path(folder)
        self.max_turns = max_turns
        self.max_conversations = max_conversations
        self.ttl_seconds = ttl_seconds
        self.max_saved_turns = max_saved_turns
        self.clock = clock
        self.on_drop = on_drop
        self._users: dict[str, OrderedDict[str, _Chat]] = {}
        self._asking: dict[tuple[str, str], list[Asking]] = {}
        self._lock = threading.Lock()
        self._load_index()

    # ---------- files ----------
    def _path(self, user_id: str, conversation_id: str) -> Path:
        key = json.dumps([user_id, conversation_id]).encode()
        return self.folder / f"{hashlib.sha256(key).hexdigest()}.jsonl"

    def _load_index(self) -> None:
        """Know every saved conversation by its header; its turns are read when they are asked for."""
        found = []
        for path in self.folder.glob("*.jsonl"):
            try:
                with path.open("rb") as fh:
                    head = json.loads(fh.readline())
                    user, conversation, title = head["user"], head["conversation"], str(head["title"])
                    if head["schema_version"] != SCHEMA_VERSION:
                        raise ValueError(f"written by another release (schema {head['schema_version']!r})")
                    turns = sum(1 for _ in fh)
                if path != self._path(user, conversation):
                    raise ValueError("the header does not belong to this file")
            except (ValueError, KeyError, TypeError) as exc:
                os.replace(path, path.with_suffix(".corrupt"))
                log.error("not a saved conversation; moved aside", extra={"file": path.name, "reason": str(exc)})
                continue
            found.append((user, conversation, _Chat(path, title, path.stat().st_mtime, turns)))
        for user, conversation, chat in sorted(found, key=lambda x: x[2].seen):
            self._users.setdefault(user, OrderedDict())[conversation] = chat

    def _turns(self, chat: _Chat) -> list[Turn]:
        out = []
        lines = chat.path.read_bytes().decode("utf-8", errors="replace").split("\n")
        for n, line in enumerate(lines[1:], start=2):
            if not line:
                continue
            try:
                out.append(Turn.from_line(line))
            except (ValueError, KeyError, TypeError) as exc:
                log.error(
                    "saved turn unreadable; skipped", extra={"file": chat.path.name, "line": n, "reason": str(exc)}
                )
        return out[-self.max_saved_turns :]

    @staticmethod
    def _append(path: Path, line: str) -> None:
        """Add a line and wait until it is on disk; on an error the file is as it was."""
        fd = os.open(path, os.O_RDWR | os.O_APPEND)
        try:
            size = os.fstat(fd).st_size
            whole = os.pread(fd, 1, size - 1) == b"\n"  # else a crash cut the last line short: start a new one
            data = (line if whole else "\n" + line).encode("utf-8")
            try:
                while data:
                    data = data[os.write(fd, data) :]
                os.fsync(fd)
            except OSError:
                os.ftruncate(fd, size)
                raise
        finally:
            os.close(fd)

    # ---------- conversations ----------
    def _expire(self, now: float) -> None:
        for user in list(self._users):
            convs = self._users[user]
            for cid in [c for c, chat in convs.items() if now - chat.seen > self.ttl_seconds]:
                self._dropped(user, cid, convs.pop(cid))
            if not convs:
                del self._users[user]

    def _find(self, user_id: str, conversation_id: str) -> _Chat | None:
        self._expire(self.clock())
        convs = self._users.get(user_id)
        if not convs or conversation_id not in convs:
            return None
        convs.move_to_end(conversation_id)
        return convs[conversation_id]

    def context(self, user_id: str, conversation_id: str, permitted: Set[str] = frozenset()) -> Context:
        """The messages a model is shown, oldest first, and the data classes and files of the turns they come from.

        A turn that rests on a file outside `permitted`, the files its user may read now, is left out. All of it is
        empty for a new or expired conversation. Whoever replays the messages to a model must route under those
        classes and the class each of those files has now, and record the files with the turn that follows.
        """
        with self._lock:
            chat = self._find(user_id, conversation_id)
            turns = [t for t in self._turns(chat)[-self.max_turns :] if t.files <= permitted] if chat else []
        messages = [m for t in turns for m in (Message("user", t.question), t.reply())]
        return Context(messages, *(set().union(*(getattr(t, k) for t in turns)) for k in _SETS))

    def history(self, user_id: str, conversation_id: str, permitted: Set[str] = frozenset()) -> list[Message]:
        """The messages of `context` alone."""
        return self.context(user_id, conversation_id, permitted).messages

    def transcript(self, user_id: str, conversation_id: str, permitted: Set[str]) -> dict[str, Any] | None:
        """The conversation as its user saw it, oldest turn first; None when there is none.

        A turn that rests on a file they may no longer read keeps its question and is marked hidden.
        """
        with self._lock:
            chat = self._find(user_id, conversation_id)
            if chat is None:
                return None
            turns = self._turns(chat)
        out: list[dict[str, Any]] = []
        for t in turns:
            hidden = not t.files <= permitted
            out.append(
                {"question": t.question, "at": t.at, "hidden": hidden}
                | ({} if hidden else {"answer": t.answer, **t.shown})
            )
        return {"id": conversation_id, "title": chat.title, "turns": out}

    @contextmanager
    def asking(self, user_id: str, conversation_id: str) -> Iterator[Asking]:
        """Held while a question is answered, so that `end` can tell the turn not to be kept (see `record`), and what
        the turn left behind after that goes too."""
        key, asking = (user_id, conversation_id), Asking()
        with self._lock:
            self._asking.setdefault(key, []).append(asking)
        try:
            yield asking
        finally:
            with self._lock:
                self._asking[key].remove(asking)
                if not self._asking[key]:
                    del self._asking[key]
                    # ended meanwhile, or its first question failed: a chat nobody has, whose notes nothing would end
                    if conversation_id not in self._users.get(user_id, ()):
                        self._dropped(user_id, conversation_id, None)

    def record(
        self,
        user_id: str,
        conversation_id: str,
        question: str,
        answer: str,
        data_classes: Iterable[str],
        reply: Message | None = None,
        files: Iterable[str] = (),
        shown: dict[str, Any] | None = None,
        asking: Asking | None = None,
        noted: Iterable[str] = (),
    ) -> None:
        """Keep one turn with the data classes and files of everything it read (and inherited).

        A turn whose conversation was ended while it was answered (`asking`) is not kept.
        """
        with self._lock:
            now = self.clock()
            chat = self._find(user_id, conversation_id)
            if asking is not None and asking.ended:
                return
            turn = Turn(
                question.encode("utf-8", errors="replace").decode("utf-8"),
                answer,
                frozenset(data_classes),
                frozenset(files),
                frozenset(noted),
                now,
                reply.provider if reply else None,
                reply.replay if reply else None,
                shown or {},
            )
            if chat is not None and chat.turns < self.max_saved_turns:
                self._append(chat.path, turn.to_line())
            else:  # a new conversation, or one that drops its oldest turn
                kept = [*self._turns(chat), turn][-self.max_saved_turns :] if chat else [turn]
                title = chat.title if chat else " ".join(kept[0].question.split())[:TITLE_CHARS]
                head = {
                    "schema_version": SCHEMA_VERSION,
                    "user": user_id,
                    "conversation": conversation_id,
                    "title": title,
                }
                chat = _Chat(self._path(user_id, conversation_id), title, now, len(kept) - 1)
                atomic_write_text(chat.path, _json_line(head) + "".join(t.to_line() for t in kept))
            os.utime(chat.path, (now, now))
            chat.seen, chat.turns = now, chat.turns + 1
            convs = self._users.setdefault(user_id, OrderedDict())
            convs[conversation_id] = chat  # last: new, or moved there by _find
            while len(convs) > self.max_conversations:
                self._dropped(user_id, *convs.popitem(last=False))

    def sweep(self) -> None:
        """Drop every conversation idle past its time-to-live now (``on_drop`` runs for each), without waiting for the
        next ask: a reader of what lives only as long as a conversation calls this first."""
        with self._lock:
            self._expire(self.clock())

    def _dropped(self, user_id: str, conversation_id: str, chat: _Chat | None) -> None:
        if chat is not None:
            chat.path.unlink(missing_ok=True)
        if self.on_drop is not None:
            self.on_drop(user_id, conversation_id)

    def end(self, user_id: str, conversation_id: str) -> bool:
        """End a conversation now: its turns are dropped and ``on_drop`` runs. True when it was still kept."""
        with self._lock:
            convs = self._users.get(user_id, OrderedDict())
            chat = convs.pop(conversation_id, None)
            if not convs:
                self._users.pop(user_id, None)
            for asking in self._asking.get((user_id, conversation_id), ()):
                asking.ended = True
            self._dropped(user_id, conversation_id, chat)
            return chat is not None

    def end_all(self, user_id: str) -> None:
        """End every conversation of a user, also one whose first question is still being answered."""
        with self._lock:
            started = [cid for user, cid in self._asking if user == user_id]
        for conversation_id in {*started, *(c["id"] for c in self.listing(user_id))}:
            self.end(user_id, conversation_id)

    def listing(self, user_id: str) -> list[dict[str, Any]]:
        """The user's conversations, last used first."""
        with self._lock:
            self._expire(self.clock())
            convs = self._users.get(user_id, OrderedDict())
            chats = [{"id": i, "title": c.title, "last_used": c.seen, "turns": c.turns} for i, c in convs.items()]
        return sorted(chats, key=lambda c: c["last_used"], reverse=True)

    def everyone(self) -> list[tuple[str, str]]:
        """Every conversation kept, as (user, conversation)."""
        with self._lock:
            return [(user, cid) for user, convs in self._users.items() for cid in convs]

    def __len__(self) -> int:
        return len(self.everyone())
