"""In-memory conversation history, bounded: turns per conversation, conversations per user, and an idle TTL.

Each recorded turn keeps the data classes of everything the turn read. A later turn in the same conversation replays
that turn's text to a model, so it inherits those classes: restricted text read in turn 1 is only ever sent, in turn 2,
to a model allowed restricted data.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .types import Message


@dataclass(frozen=True)
class Turn:
    question: str
    answer: str
    data_classes: frozenset[str]
    # what the provider that wrote the answer wants back when the turn is replayed to it (see types.Message.replay)
    provider: str | None = None
    replay: dict[str, Any] | None = None

    def reply(self) -> Message:
        """The answer as the user was shown it, after the exit check, never the model's unchecked text."""
        return Message("assistant", self.answer, provider=self.provider, replay=self.replay)


class ConversationStore:
    """Per-user conversation histories with LRU eviction and an idle time-to-live.

    - each conversation keeps at most ``max_turns`` turns (a turn is one question and its answer; older turns drop),
    - each user keeps at most ``max_conversations`` conversations (the least recently used one is evicted),
    - a conversation idle for longer than ``ttl_seconds`` is dropped the next time the store is touched,
    - ``end`` drops a conversation when its user ends it.

    ``on_drop(user_id, conversation_id)`` is called for every conversation that ends (expired, evicted or ended), so
    what lives only as long as the conversation (its chat notebook) goes with it.
    """

    def __init__(
        self,
        max_turns: int = 5,
        max_conversations: int = 50,
        ttl_seconds: float = 86_400.0,
        clock: Callable[[], float] = time.monotonic,
        on_drop: Callable[[str, str], None] | None = None,
    ) -> None:
        if max_turns < 1 or max_conversations < 1 or ttl_seconds <= 0:
            raise ValueError("conversation limits must be positive")
        self.max_turns = max_turns
        self.max_conversations = max_conversations
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self.on_drop = on_drop
        self._users: dict[str, OrderedDict[str, tuple[float, list[Turn]]]] = {}
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for user in list(self._users):
            convs = self._users[user]
            for cid in [c for c, (seen, _) in convs.items() if now - seen > self.ttl_seconds]:
                del convs[cid]
                self._dropped(user, cid)
            if not convs:
                del self._users[user]

    def context(self, user_id: str, conversation_id: str) -> tuple[list[Message], set[str]]:
        """The conversation's messages, oldest first, and the union of the data classes of the turns they come from.

        Both are empty for a new or expired conversation. Whoever replays the messages to a model must route under
        those classes too.
        """
        with self._lock:
            now = self.clock()
            self._expire(now)
            convs = self._users.get(user_id)
            if not convs or conversation_id not in convs:
                return [], set()
            convs.move_to_end(conversation_id)
            turns = convs[conversation_id][1]
            messages = [m for t in turns for m in (Message("user", t.question), t.reply())]
            classes: set[str] = set().union(*(t.data_classes for t in turns))
            return messages, classes

    def history(self, user_id: str, conversation_id: str) -> list[Message]:
        """A copy of the conversation's messages, oldest first (empty for a new or expired conversation)."""
        return self.context(user_id, conversation_id)[0]

    def record(
        self,
        user_id: str,
        conversation_id: str,
        question: str,
        answer: str,
        data_classes: set[str] | frozenset[str],
        reply: Message | None = None,
    ) -> None:
        """Keep one turn with the data classes of everything it read (and inherited); the oldest turns drop first."""
        with self._lock:
            now = self.clock()
            self._expire(now)
            convs = self._users.setdefault(user_id, OrderedDict())
            _, turns = convs.pop(conversation_id, (now, []))
            turn = Turn(question, answer, frozenset(data_classes))
            if reply is not None:
                turn = replace(turn, provider=reply.provider, replay=reply.replay)
            turns = [*turns, turn][-self.max_turns :]
            convs[conversation_id] = (now, turns)
            while len(convs) > self.max_conversations:
                evicted, _ = convs.popitem(last=False)
                self._dropped(user_id, evicted)

    def sweep(self) -> None:
        """Drop every conversation idle past its time-to-live now (``on_drop`` runs for each), without waiting for the
        next ask: a reader of what lives only as long as a conversation calls this first."""
        with self._lock:
            self._expire(self.clock())

    def _dropped(self, user_id: str, conversation_id: str) -> None:
        if self.on_drop is not None:
            self.on_drop(user_id, conversation_id)

    def end(self, user_id: str, conversation_id: str) -> bool:
        """End a conversation now: its turns are dropped and ``on_drop`` runs. True when it was still kept."""
        with self._lock:
            convs = self._users.get(user_id, OrderedDict())
            kept = convs.pop(conversation_id, None) is not None
            if not convs:
                self._users.pop(user_id, None)
            self._dropped(user_id, conversation_id)
            return kept

    def conversations(self, user_id: str) -> list[str]:
        with self._lock:
            self._expire(self.clock())
            return list(self._users.get(user_id, {}))

    def __len__(self) -> int:
        with self._lock:
            return sum(len(c) for c in self._users.values())
