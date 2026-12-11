"""In-memory conversation history, bounded: turns per conversation, conversations per user, and an idle TTL."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from .types import Message


class ConversationStore:
    """Per-user conversation histories with LRU eviction and an idle time-to-live.

    - each conversation keeps at most ``max_turns`` turns (a turn is one question and its answer; older turns drop),
    - each user keeps at most ``max_conversations`` conversations (the least recently used one is evicted),
    - a conversation idle for longer than ``ttl_seconds`` is dropped the next time the store is touched.
    """

    def __init__(
        self,
        max_turns: int = 5,
        max_conversations: int = 50,
        ttl_seconds: float = 86_400.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_turns < 1 or max_conversations < 1 or ttl_seconds <= 0:
            raise ValueError("conversation limits must be positive")
        self.max_turns = max_turns
        self.max_conversations = max_conversations
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self._users: dict[str, OrderedDict[str, tuple[float, list[Message]]]] = {}
        self._lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for user in list(self._users):
            convs = self._users[user]
            for cid in [c for c, (seen, _) in convs.items() if now - seen > self.ttl_seconds]:
                del convs[cid]
            if not convs:
                del self._users[user]

    def history(self, user_id: str, conversation_id: str) -> list[Message]:
        """A copy of the conversation's messages, oldest first (empty for a new or expired conversation)."""
        with self._lock:
            now = self.clock()
            self._expire(now)
            convs = self._users.get(user_id)
            if not convs or conversation_id not in convs:
                return []
            convs.move_to_end(conversation_id)
            return list(convs[conversation_id][1])

    def record(self, user_id: str, conversation_id: str, question: str, answer: str) -> None:
        with self._lock:
            now = self.clock()
            self._expire(now)
            convs = self._users.setdefault(user_id, OrderedDict())
            _, messages = convs.pop(conversation_id, (now, []))
            messages = [*messages, Message("user", question), Message("assistant", answer)]
            messages = messages[-2 * self.max_turns :]
            convs[conversation_id] = (now, messages)
            while len(convs) > self.max_conversations:
                convs.popitem(last=False)

    def conversations(self, user_id: str) -> list[str]:
        with self._lock:
            self._expire(self.clock())
            return list(self._users.get(user_id, {}))

    def __len__(self) -> int:
        with self._lock:
            return sum(len(c) for c in self._users.values())
