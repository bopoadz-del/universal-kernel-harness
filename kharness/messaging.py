"""Messages in and out, whatever service carries them (kharness/providers).

In: a delivery the service signed becomes structured turns. Each is kept once, by the id the service gave it, for the
user its sender is set up as; a sender nobody set up is refused. An attachment goes the way of any upload
(``Harness.upload``): read in full, given its access rule and data class, or refused with the reason kept beside the
message. What a message says reaches a model only when it reads it, as data.

Out: ``send_message``, an outward action (kharness/egress.py). The destination is one of the config's, and its figures
are checked like an answer's.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .contract import DENIED, INVALID, MESSAGE, OK, Outcome, Refusal, Span, names
from .egress import Caller, EgressDoor, Plan
from .people import User
from .providers.base import Attachment, InboundMessage, MessagingProvider, ReadFailed
from .state import read_or_set_aside, state_lock, write_state
from .types import whole_text

KIND = "message"
RECEIVED = "messages"  # what a user received, where it stands among what counts for a data class
SHOWN_CHARS = 4000  # of one message's text, to a model
FOLDER_CHARS, POINTER_CHARS, MARK_CHARS = 40, 16, 8  # of a digest: a user's folder, a message, an attachment's mark
DELIVERY_WAIT_SECONDS = 300.0  # for the delivery before it, which may fetch large attachments
STEM_BYTES, ENDING_BYTES = 120, 32  # of the name an attachment is stored under


@dataclass(frozen=True)
class Destination:
    name: str
    address: str
    groups: frozenset[str]  # who may send there; empty: every user

    def open_to(self, user: User) -> bool:
        return not self.groups or bool(self.groups & user.groups)


class MessagingDoor(EgressDoor):
    tool = "send_message"

    def __init__(
        self,
        provider: MessagingProvider,
        destinations: list[Destination],
        senders: dict[str, str],
        consent: str,
        data_classes: frozenset[str],
        inbound_class: str,
    ) -> None:
        """`senders`: the user behind each address. Addresses are in the provider's one written form."""
        self.provider = provider
        self.destinations = destinations
        self.senders = senders
        self.consent = consent
        self.data_classes = data_classes
        self.inbound_class = inbound_class

    def allowed(self, user: User) -> list[Destination]:
        return [d for d in self.destinations if d.open_to(user)]

    def _destination(self, user: User, to: str) -> Destination:
        allowed = self.allowed(user)
        try:
            address = self.provider.address(to)
        except ValueError:
            address = None
        for d in allowed:
            if to == d.name or address == d.address:
                return d
        raise Refusal(DENIED, f"{to!r} is not an allowed destination; allowed: {names(d.name for d in allowed)}")

    def plan(self, who: Caller, arguments: dict[str, Any]) -> Plan:
        d = self._destination(who.user, arguments["to"])
        text = who.checked_text(arguments["text"])
        if len(text) > self.provider.max_text:
            raise Refusal(INVALID, f"text is longer than the {self.provider.max_text} characters one message may have")
        checked = {"to": d.address, "text": text}
        return Plan(checked, {"to": f"{d.name} ({d.address})", "text": text})

    def recheck(self, user: User, arguments: dict[str, Any]) -> None:
        self._destination(user, arguments["to"])

    def execute(self, arguments: dict[str, Any]) -> Outcome:
        message_id = self.provider.send(arguments["to"], arguments["text"])
        return Outcome(
            OK, {"message_id": message_id}, no_span="the service took the message; it is no source for a figure"
        )


@dataclass
class ReceivedMessage:
    """One received message as a turn: who said what, when, and with which files."""

    message_id: str
    user: str
    sender: str
    timestamp: str
    body: str
    data_class: str
    received: float
    attachments: list[dict[str, Any]]  # name and content type, and file_id and path, or why it was refused

    @property
    def pointer(self) -> str:
        return "msg_" + hashlib.sha256(self.message_id.encode()).hexdigest()[:POINTER_CHARS]

    def view(self) -> dict[str, Any]:
        d = asdict(self)
        return {k: d[k] for k in ("message_id", "sender", "timestamp", "attachments")} | {
            "pointer": self.pointer,
            "body": self.body[:SHOWN_CHARS],
        }

    def span(self) -> Span:
        return Span(self.pointer, MESSAGE, self.body[:SHOWN_CHARS], {"sender": self.sender, "at": self.timestamp})


class Inbox:
    """Received messages on disk, one file each, in a folder for each user."""

    def __init__(self, root: Path, keep: int) -> None:
        self.root = Path(root)
        self.keep = keep  # messages kept for each user
        self._lock = threading.Lock()
        self._delivery = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def one_delivery(self) -> Iterator[None]:
        """One delivery at a time, here and among the servers that share the state directory: a message that comes
        twice at once is taken in once."""
        with self._delivery, state_lock(self.root, alone=True, seconds=DELIVERY_WAIT_SECONDS):
            yield

    def _folder(self, user: str) -> Path:
        return self.root / hashlib.sha256(user.encode()).hexdigest()[:FOLDER_CHARS]

    def _path(self, user: str, message_id: str) -> Path:
        return self._folder(user) / f"{hashlib.sha256(message_id.encode()).hexdigest()}.json"

    def has(self, user: str, message_id: str) -> bool:
        return self._path(user, message_id).exists()

    def add(self, message: ReceivedMessage) -> None:
        with self._lock:
            write_state(self._path(message.user, message.message_id), KIND, asdict(message))
            for old in self.of_user(message.user)[: -self.keep]:
                self._path(old.user, old.message_id).unlink(missing_ok=True)

    def of_user(self, user: str) -> list[ReceivedMessage]:
        """Oldest first, by the time they were sent."""
        paths = self._folder(user).glob("*.json")
        found = [read_or_set_aside(p, KIND, lambda d: ReceivedMessage(**d)) for p in paths]
        return sorted((m for m in found if m is not None), key=lambda m: (m.timestamp, m.received))


Upload = Callable[[User, str, bytes, str], dict[str, Any]]


class Receiver:
    """Takes the service's deliveries in."""

    def __init__(
        self,
        door: MessagingDoor,
        inbox: Inbox,
        user_for: Callable[[str], User | None],
        upload: Upload,
        max_bytes: int,
        audit: Callable[[str, dict[str, Any]], Any],
        clock: Callable[[], float],
    ) -> None:
        self.door = door
        self.inbox = inbox
        self.user_for = user_for
        self.upload = upload  # stores an attachment: its file_id and path, or the reason in "refused"
        self.max_bytes = max_bytes
        self.audit = audit
        self.clock = clock

    def take(self, headers: dict[str, str], body: bytes) -> dict[str, int]:
        """Keep the messages of one delivery. Raises PermissionError when the service did not sign it."""
        if not self.door.provider.authentic(headers, body):
            raise PermissionError("not signed by the messaging service")
        counts = {"received": 0, "repeated": 0, "refused": 0}
        with self.inbox.one_delivery():
            for message in self.door.provider.messages(body):
                counts[self._take_one(_whole(message))] += 1
        return counts

    def _take_one(self, m: InboundMessage) -> str:
        user_id = self.door.senders.get(m.sender)
        user = self.user_for(user_id) if user_id else None
        if user is None:
            why = "no user is set up for this sender" if user_id is None else f"user {user_id} may not sign in"
            self.audit("message_refused", {"sender": m.sender, "message_id": m.message_id, "reason": why})
            return "refused"
        if self.inbox.has(user.id, m.message_id):
            return "repeated"
        attachments = []
        for n, a in enumerate(m.attachments, start=1):
            about: dict[str, Any] = {"name": a.name, "content_type": a.content_type}
            try:
                data = self.door.provider.fetch(a, self.max_bytes)
            except ReadFailed as exc:
                attachments.append(about | {"refused": f"it could not be fetched: {exc}"})
                continue
            name = stored_name(m, a.name, a.content_type, n)
            attachments.append(about | self.upload(user, name, data, self._class()))
        self.inbox.add(
            ReceivedMessage(
                m.message_id, user.id, m.sender, m.timestamp, m.body, self._class(), self.clock(), attachments
            )
        )
        self.audit(
            "message_received",
            {
                "user": user.id,
                "sender": m.sender,
                "message_id": m.message_id,
                "attachments": attachments,
                "data_class": self._class(),
            },
        )
        return "received"

    def _class(self) -> str:
        return self.door.inbound_class


def _whole(m: InboundMessage) -> InboundMessage:
    """The message with every text in it fit to be stored and shown."""
    files = [Attachment(a.ref, whole_text(a.name), whole_text(a.content_type)) for a in m.attachments]
    return InboundMessage(whole_text(m.message_id), whole_text(m.sender), m.timestamp, whole_text(m.body), files)


def _fit(text: str, size: int) -> str:
    """The start of a text, of at most `size` bytes as a file system counts them."""
    return text.encode()[:size].decode(errors="ignore")


def stored_name(m: InboundMessage, name: str, content_type: str, n: int) -> str:
    """The upload's name for an attachment: its own, with a mark of its message, so it never replaces another file."""
    path = PurePosixPath(name.replace("\\", "/"))
    ending = path.suffix or mimetypes.guess_extension(content_type.split(";")[0].strip()) or ""
    mark = hashlib.sha256(json.dumps([m.message_id, n]).encode()).hexdigest()[:MARK_CHARS]
    stem = "".join(c if c.isalnum() or c in " ._-" else "_" for c in path.stem).strip(" .") or "attachment"
    return f"{_fit(stem, STEM_BYTES)}-{mark}{_fit(ending, ENDING_BYTES)}"
