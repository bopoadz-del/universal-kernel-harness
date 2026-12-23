"""Outward actions: checked against the allowlist, shown to their user, carried out at most once, and always on record.

Whatever acts outside a chat (a message sent, cells written, a step the clock carries out) is an ``Action``: one file
in the state directory, from the moment it is asked for until long after it ended. The order is always the same:

1. ``plan``: the door checks the arguments, the destination and every figure, and prepares what the user is shown.
2. Consent, where the policy asks for it. ``user``: its user approves it, on any signed-in page. ``device``: only with
   a proof made with a key kept on that user's own device (`device_proof`), so an approval sent from anywhere else is
   rejected. The approval names the action's digest, so what is carried out is what was shown.
3. ``recheck``: just before it is carried out, everything that may have changed since is checked again.
4. The action's file says ``started`` before the door is called, and only one caller can put it there. The door is
   called once. When nobody can tell how that ended (a timeout, a crash), the action ends ``unknown``: a write is never
   repeated.

Every refusal is a row of the audit log, and so is every execution, as a trace event.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from .contract import (
    BY_APPROVAL,
    BY_MODEL,
    BY_SCHEDULE,
    DENIED,
    FAILED,
    INVALID,
    OK,
    UNKNOWN,
    UNSUPPORTED,
    Outcome,
    Refusal,
    Span,
    names,
    trace_event,
)
from .people import User
from .providers.base import OutcomeUnknown, ReadFailed, WriteRejected
from .state import read_or_set_aside, state_lock, write_state

log = logging.getLogger("kharness.egress")
KIND = "action"
ACTIONS = "actions"  # their folder in the state directory
OWNER_CHARS, ID_CHARS = 12, 20  # of its user's digest and its own, by which an action is known
OWNER_END = len("act_") + OWNER_CHARS
FILE_NAME_CHARS = 40
PURGE_EVERY_SECONDS = 3600
BROKE_OFF = "the server failed while it was carried out"
CANNOT_TELL = "nobody can tell whether it was done"

NO_CONSENT, USER, DEVICE = "none", "user", "device"
CONSENT_LEVELS = (NO_CONSENT, USER, DEVICE)  # from the weakest to the strongest

WAITING, READY, STARTED = "waiting", "ready", "started"
DONE, FAILED_STATE, UNKNOWN_STATE = "done", "failed", "unknown"
REFUSED, DECLINED, EXPIRED, CANCELLED, MISSED = "refused", "declined", "expired", "cancelled", "missed"
OPEN = (WAITING, READY, STARTED)
ENDED = (DONE, FAILED_STATE, UNKNOWN_STATE, REFUSED, DECLINED, EXPIRED, CANCELLED, MISSED)
WITHDRAWN = (DECLINED, EXPIRED, CANCELLED)  # nothing was done and nothing will be: it may be asked for again
STATE_OF = {FAILED: FAILED_STATE, UNKNOWN: UNKNOWN_STATE, DENIED: REFUSED, UNSUPPORTED: REFUSED, INVALID: REFUSED}


@dataclass
class Action:
    id: str
    user: str
    conversation: str | None
    turn: str
    tool: str
    arguments: dict[str, Any]  # as checked: what is carried out, never the model's own text
    digest: str
    shown: dict[str, Any]  # what its user sees before deciding
    consent_level: str
    data_classes: list[str]
    files: list[str]  # what it rests on: its user must still be allowed to read them when it is carried out
    noted: list[str]  # files behind the notes its turn was shown: they count for the data class only
    created: float
    expires: float  # when a missing approval no longer counts
    due: float | None = None  # None: at once
    state: str = WAITING
    consent: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    next_try: float = 0.0
    started: float | None = None
    ended: float | None = None
    result: dict[str, Any] | None = None
    spans: list[dict[str, Any]] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        """The action as its user and the model see it."""
        due = {"due": datetime.fromtimestamp(self.due, UTC).isoformat()} if self.due is not None else {}
        done = {"result": self.result} if self.result is not None else {}
        return {"id": self.id, "tool": self.tool, "state": self.state, **due, "shown": self.shown, **done}

    def may_be_asked_again(self) -> bool:
        """It ended without this server ever starting it: withdrawn, or open in a backup that was restored since."""
        return self.state in WITHDRAWN or (self.state == UNKNOWN_STATE and self.started is None)

    def approved_since(self, moment: float) -> bool:
        at = self.consent.get("at")
        return at is not None and datetime.fromisoformat(at).timestamp() >= moment

    @classmethod
    def from_dict(cls, d: Any) -> Action:
        action = cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})
        if action.state not in OPEN + ENDED or action.consent_level not in CONSENT_LEVELS:
            raise ValueError(f"bad action record {action.id!r}")
        return action


@dataclass(frozen=True)
class Plan:
    """What a door is ready to do: the arguments as checked, and what the user is shown of them."""

    arguments: dict[str, Any]
    shown: dict[str, Any]


class Caller(Protocol):
    """Who asks for an action: a session of the model loop (kharness/orchestrator.py)."""

    user: User
    conversation_id: str | None
    turn_id: str
    noted_files: set[str]

    def data_classes(self) -> set[str]: ...
    def files(self) -> set[str]: ...
    def take_on(self, data_class: str, source: str) -> None: ...
    def checked_text(self, text: str) -> str: ...
    def check_number(self, value: float, source: str | None) -> None: ...


class EgressDoor(ABC):
    """One outward tool: what may be done with it, and how."""

    tool: str
    consent: str
    data_classes: frozenset[str]  # what the provider behind it may receive

    @abstractmethod
    def plan(self, who: Caller, arguments: dict[str, Any]) -> Plan:
        """Check the arguments. Changes nothing outside. Raises Refusal."""

    @abstractmethod
    def recheck(self, user: User, arguments: dict[str, Any]) -> None:
        """Check again what may have changed since `plan`. Raises Refusal, or ReadFailed when it could not look."""

    @abstractmethod
    def execute(self, arguments: dict[str, Any]) -> Outcome:
        """Do it, once. Raises WriteRejected when it did not happen and OutcomeUnknown when nobody can tell."""


def digest_of(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _owner(user_id: str) -> str:
    """How the id of each of this user's actions begins."""
    return "act_" + digest_of(user_id)[:OWNER_CHARS]


def device_proof(key: str, action_id: str, digest: str) -> str:
    """What a user's device answers with: an HMAC-SHA256 of the action's id and digest under that device's key."""
    return hmac.new(key.encode(), f"{action_id}:{digest}".encode(), hashlib.sha256).hexdigest()


class ActionStore:
    """The actions on disk, one file each: those still open in one folder, those that ended in one for each user."""

    def __init__(self, root: Path, keep_seconds: float) -> None:
        self.root = Path(root)
        self.keep_seconds = keep_seconds
        self._lock = threading.RLock()
        for folder in ("open", "ended"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)

    def _ended(self, owner: str) -> Path:
        return self.root / "ended" / hashlib.sha256(owner.encode()).hexdigest()[:FILE_NAME_CHARS]

    def _path(self, folder: str, action_id: str) -> Path:
        where = self._ended(action_id[:OWNER_END]) if folder == "ended" else self.root / folder
        return where / f"{hashlib.sha256(action_id.encode()).hexdigest()[:FILE_NAME_CHARS]}.json"

    @contextmanager
    def held(self) -> Iterator[None]:
        """Alone with the actions, in this process and among the servers that share the state directory."""
        with self._lock, state_lock(self.root, alone=True):
            yield

    def get(self, action_id: str) -> Action | None:
        for folder in ("ended", "open"):  # ended first: a crash between the two writes of `save` leaves both
            action = _read(self._path(folder, action_id))
            if action is not None:
                return action
        return None

    def save(self, action: Action, afresh: bool = False) -> None:
        ended = action.state in ENDED
        if afresh:
            self._path("ended", action.id).unlink(missing_ok=True)
        write_state(self._path("ended" if ended else "open", action.id), KIND, asdict(action))
        if ended:
            self._path("open", action.id).unlink(missing_ok=True)

    def open_actions(self) -> list[Action]:
        return _oldest_first(_read(path) for path in (self.root / "open").glob("*.json"))

    def of_user(self, user_id: str, newest: int) -> list[Action]:
        """This user's actions, oldest first: every open one, and the `newest` of those that ended."""
        ended = sorted(self._ended(_owner(user_id)).glob("*.json"), key=_written, reverse=True)[:newest]
        found = {a.id: a for a in self.open_actions() if a.user == user_id}
        found |= {a.id: a for a in map(_read, ended) if a is not None}
        return _oldest_first(found.values())

    def end_open(self, reason: str, now: float) -> int:
        """End every open action as one nobody can tell the outcome of. Returns how many there were."""
        found = self.open_actions()
        for action in found:
            outcome = Outcome(UNKNOWN, {"reason": reason}, no_span=CANNOT_TELL, consent=action.consent)
            self.save(replace(action, state=UNKNOWN_STATE, ended=now, result=outcome.result()))
        return len(found)

    def purge(self, now: float) -> None:
        for action in _oldest_first(_read(path) for path in (self.root / "ended").glob("*/*.json")):
            if action.ended is not None and now - action.ended > self.keep_seconds:
                self._path("ended", action.id).unlink(missing_ok=True)


def _read(path: Path) -> Action | None:
    return read_or_set_aside(path, KIND, Action.from_dict)


def _written(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except FileNotFoundError:  # purged meanwhile
        return 0.0


def _oldest_first(actions: Iterable[Action | None]) -> list[Action]:
    return sorted((a for a in actions if a is not None), key=lambda a: (a.created, a.id))


@dataclass(frozen=True)
class EgressLimits:
    max_open: int = 50  # actions one user may have waiting or scheduled
    approval_seconds: float = 86_400.0  # how long an action waits for its approval
    keep_seconds: float = 90 * 86_400.0  # how long an ended action stays on record
    stale_seconds: float = 900.0  # a started action no server finished by then ended unknown


class Egress:
    """The one way out. `door_for` gives the door behind a tool, or raises a Refusal that names what is missing."""

    def __init__(
        self,
        store: ActionStore,
        limits: EgressLimits,
        door_for: Callable[[str], EgressDoor],
        user_for: Callable[[str], User | None],
        may_read: Callable[[User, set[str]], bool],
        classes_now: Callable[[set[str]], set[str]],
        audit: Callable[[str, dict[str, Any]], Any],
        now: Callable[[], datetime],
    ) -> None:
        self.store = store
        self.limits = limits
        self.door_for = door_for
        self.user_for = user_for
        self.may_read = may_read  # whether this user may still read all of these files
        self.classes_now = classes_now  # the data classes these files have now
        self.audit = audit
        self.now = now
        self._purged = 0.0

    # ---------- asking ----------
    def submit(self, who: Caller, tool: str, arguments: dict[str, Any], due: float | None = None) -> Outcome:
        """Take an action on: carry it out now, keep it until it is due, or ask its user first."""
        try:
            return self._submit(who, tool, arguments, due)
        except Refusal as exc:
            consent = exc.consent or {"decision": "denied", "reason": exc.reason}
            exc.consent = consent
            action = exc.fields.get("action") or {}
            row: dict[str, Any] = {
                "user": who.user.id,
                "conversation": who.conversation_id,
                "turn": who.turn_id,
                "tool": tool,
            }
            row["files_behind"] = sorted(who.files())
            self.audit("egress_denied", row | {"status": exc.status, "reason": exc.reason, "action": action.get("id")})
            raise

    def _submit(self, who: Caller, tool: str, arguments: dict[str, Any], due: float | None) -> Outcome:
        door = self.door_for(tool)
        plan = door.plan(who, arguments)
        classes = who.data_classes()
        self._check_classes(door, classes)
        now = self.now().timestamp()
        digest = digest_of(tool, plan.arguments, due)
        own = digest_of(who.user.id, who.conversation_id, digest, None if due else time.time_ns())
        action = Action(
            id=_owner(who.user.id) + own[:ID_CHARS],
            user=who.user.id,
            conversation=who.conversation_id,
            turn=who.turn_id,
            tool=tool,
            arguments=plan.arguments,
            digest=digest,
            shown=plan.shown,
            consent_level=door.consent,
            data_classes=sorted(classes),
            files=sorted(who.files()),
            noted=sorted(who.noted_files),
            created=now,
            expires=due if due is not None else now + self.limits.approval_seconds,
            due=due,
        )
        if door.consent == NO_CONSENT:
            action.state = READY
            action.consent = {"decision": "not_required", "policy": NO_CONSENT}
        else:
            action.consent = {"decision": "missing", "policy": door.consent}
        action = self._add(action)
        if action.state not in (WAITING, READY):
            raise Refusal(DENIED, f"this step was already taken up: it is {action.state}", action=action.view())
        if action.state == WAITING:
            raise Refusal(
                DENIED,
                "it needs the user's approval first: they are shown it now, and it is carried out when they approve"
                + (" on their own device" if door.consent == DEVICE else ""),
                dict(action.consent),
                action=action.view(),
            )
        if due is None:
            outcome = self.fire(action.id, BY_MODEL)
            if outcome is None:
                raise Refusal(DENIED, "it was already taken up", dict(action.consent), action=action.view())
            if outcome.status in (DENIED, UNSUPPORTED):
                raise Refusal(outcome.status, outcome.fields["reason"], outcome.consent)
            return outcome
        return Outcome(
            OK, {"action": action.view()}, no_span="it is scheduled; nothing is written yet", consent=action.consent
        )

    def _add(self, action: Action) -> Action:
        """Keep a new action. The same scheduled step, or one that still waits, is the one already there."""
        with self.store.held():
            mine = [a for a in self.store.open_actions() if a.user == action.user]
            same = self.store.get(action.id) if action.due is not None else None
            waiting = (a for a in mine if a.state == WAITING and a.expires > action.created)
            same = same or next(
                (a for a in waiting if (a.conversation, a.digest) == (action.conversation, action.digest)), None
            )
            if same is not None and not same.may_be_asked_again():
                return same
            if len(mine) >= self.limits.max_open:
                raise Refusal(DENIED, f"{len(mine)} actions already wait or are scheduled, the most one user may have")
            self.store.save(action, afresh=True)
        return action

    def _check_classes(self, door: EgressDoor, classes: set[str]) -> None:
        over = classes - door.data_classes
        if over:
            raise Refusal(DENIED, f"it rests on {names(over)} data, which may not go to the provider behind it")

    # ---------- deciding ----------
    def decide(self, user: User, action_id: str, approve: bool, proof: str | None = None) -> Outcome | None:
        """The user's own answer to an action that waits. Approved and due at once, it is carried out here.

        Raises LookupError when there is no such action of theirs that waits, and Refusal when this approval does not
        count. None: approved, and it is carried out when it is due.
        """
        with self.store.held():
            action = self._waiting(user, action_id)
            now = self.now()
            if not approve:
                consent = {"decision": "declined", "policy": action.consent_level, "by": user.id, "at": now.isoformat()}
                self._end(replace(action, state=DECLINED, consent=consent), now)
                self.audit("action_declined", {"user": user.id, "action": action.id, "tool": action.tool})
                return Outcome(DENIED, {"reason": "its user declined it"}, no_span="nothing was done", consent=consent)
            channel = DEVICE if self._proved(user, action, proof) else "remote"
            if action.consent_level == DEVICE and channel != DEVICE:
                reason = (
                    "this action can only be approved from the user's own device"
                    if user.device_key_env
                    else f"user {user.id} has no device_key_env in the config, so nothing can prove their device"
                )
                self.audit(
                    "approval_rejected",
                    {"user": user.id, "action": action.id, "tool": action.tool, "channel": channel, "reason": reason},
                )
                raise Refusal(DENIED, reason, {"decision": "missing", "policy": DEVICE})
            action.consent = {
                "decision": "granted",
                "policy": action.consent_level,
                "by": user.id,
                "channel": channel,
                "at": now.isoformat(),
                "digest": action.digest,
            }
            action.state = READY
            self.store.save(action)
        self.audit("action_approved", {"user": user.id, "action": action.id, "tool": action.tool, "channel": channel})
        return self.carry_out(action.id, BY_APPROVAL) if action.due is None else None

    def _waiting(self, user: User, action_id: str) -> Action:
        action = self.store.get(action_id)
        if action is None or action.user != user.id:
            raise LookupError("no such action")
        now = self.now()
        if action.state == WAITING and now.timestamp() >= action.expires:
            self._end(replace(action, state=EXPIRED), now)
            raise LookupError("this action waited too long for its approval and no longer counts")
        if action.state != WAITING:
            raise LookupError(f"this action no longer waits: it is {action.state}")
        return action

    @staticmethod
    def _proved(user: User, action: Action, proof: str | None) -> bool:
        key = os.environ.get(user.device_key_env, "") if user.device_key_env else ""
        return bool(key and proof) and hmac.compare_digest(
            device_proof(key, action.id, action.digest).encode(), str(proof).encode()
        )

    def cancel(self, user: User, action_id: str) -> Action:
        with self.store.held():
            action = self.store.get(action_id)
            if action is None or action.user != user.id:
                raise LookupError("no such action")
            if action.state not in (WAITING, READY):
                raise LookupError(f"it cannot be cancelled any more: it is {action.state}")
            action = self._end(replace(action, state=CANCELLED), self.now())
        self.audit("action_cancelled", {"user": user.id, "action": action.id, "tool": action.tool})
        return action

    # ---------- carrying out ----------
    def carry_out(self, action_id: str, by: str) -> Outcome | None:
        """`fire`, with its trace event: for the approval and the clock, which have no turn of the model around them."""
        at, started = self.now(), time.monotonic()
        outcome = self.fire(action_id, by)
        if outcome is not None:
            self.trace(action_id, outcome, at, time.monotonic() - started, by)
        return outcome

    def trace(self, action_id: str, outcome: Outcome, at: datetime, seconds: float, by: str) -> None:
        action = self.store.get(action_id)
        if action is None:
            raise LookupError("no such action")
        about: dict[str, Any] = {"user": action.user, "conversation": action.conversation, "turn": action.turn}
        about["files_behind"] = action.files
        event = trace_event(action.id, action.tool, action.arguments, outcome, at, seconds, by, **about)
        self.audit("trace", event)
        if outcome.status in (DENIED, UNSUPPORTED):
            row = about | {"tool": action.tool, "status": outcome.status, "action": action.id}
            self.audit("egress_denied", row | {"reason": outcome.fields.get("reason")})

    def fire(self, action_id: str, by: str) -> Outcome | None:
        """Carry out an action that is ready, at most once. None: it was not ready, so somebody else has it.

        Raises ReadFailed when what must be looked at first could not be read: nothing was done and it is still ready.
        """
        action = self.store.get(action_id)
        if action is None or action.state != READY:
            return None
        try:
            door = self._recheck(action)
        except Refusal as exc:
            outcome = exc.outcome()
            outcome.consent = action.consent
            return outcome if self._claim(action_id, STATE_OF[exc.status], outcome) else None
        except ReadFailed as exc:
            if by == BY_SCHEDULE:
                raise
            outcome = Outcome(FAILED, {"reason": f"nothing was done: {exc}"}, no_span="nothing was done")
            outcome.consent = action.consent
            return outcome if self._claim(action_id, FAILED_STATE, outcome) else None
        if not self._claim(action_id, STARTED):
            return None
        try:
            outcome = door.execute(action.arguments)
        except WriteRejected as exc:
            outcome = Outcome(FAILED, {"reason": str(exc)}, no_span="nothing was done")
        except OutcomeUnknown as exc:
            outcome = Outcome(UNKNOWN, {"reason": str(exc)}, no_span=CANNOT_TELL)
        except Exception as exc:
            log.exception("an outward action failed in a way nobody expected", extra={"action": action_id})
            outcome = Outcome(UNKNOWN, {"reason": f"{BROKE_OFF} ({type(exc).__name__})"}, no_span=CANNOT_TELL)
        except BaseException as exc:  # the server is being stopped: put it on record, then stop
            reason = f"{BROKE_OFF} ({type(exc).__name__})"
            outcome = Outcome(UNKNOWN, {"reason": reason}, no_span=CANNOT_TELL, consent=action.consent)
            self._finish(action_id, outcome)
            self.trace(action_id, outcome, self.now(), 0.0, by)
            raise
        outcome.consent = action.consent
        self._finish(action_id, outcome)
        return outcome

    def give_up(self, action_id: str, state: str, reason: str) -> bool:
        """End a ready action that will not be carried out, with its one trace event."""
        action = self.store.get(action_id)
        outcome = Outcome(FAILED, {"reason": reason}, no_span="nothing was done")
        if action is None:
            return False
        outcome.consent = action.consent
        if not self._claim(action_id, state, outcome):
            return False
        self.trace(action_id, outcome, self.now(), 0.0, BY_SCHEDULE)
        return True

    def _recheck(self, action: Action) -> EgressDoor:
        if digest_of(action.tool, action.arguments, action.due) != action.digest:
            raise Refusal(DENIED, "its record was changed after it was asked for")
        user = self.user_for(action.user)
        if user is None:
            raise Refusal(DENIED, "its user may no longer sign in")
        door = self.door_for(action.tool)
        if CONSENT_LEVELS.index(door.consent) > CONSENT_LEVELS.index(action.consent_level):
            raise Refusal(DENIED, f"the policy now asks for consent by {door.consent}, which this action has not")
        if door.consent != NO_CONSENT and action.consent.get("digest") != action.digest:
            raise Refusal(DENIED, "its approval is not for what it would do")
        self._check_classes(door, set(action.data_classes) | self.classes_now({*action.files, *action.noted}))
        if not self.may_read(user, set(action.files)):
            raise Refusal(DENIED, "a file or sheet it rests on is gone, or is no longer shared with its user")
        door.recheck(user, action.arguments)
        return door

    def _claim(self, action_id: str, state: str, outcome: Outcome | None = None) -> bool:
        """Move a ready action on. False when it is no longer ready: only one caller ever gets True."""
        with self.store.held():
            action = self.store.get(action_id)
            if action is None or action.state != READY:
                return False
            if outcome is None:
                self.store.save(replace(action, state=state, started=self.now().timestamp()))
            else:
                self._end(replace(action, state=state), self.now(), outcome)
        return True

    def _finish(self, action_id: str, outcome: Outcome) -> None:
        with self.store.held():
            action = self.store.get(action_id)
            if action is not None:
                self._end(replace(action, state=STATE_OF.get(outcome.status, DONE)), self.now(), outcome)

    def _end(self, action: Action, now: datetime, outcome: Outcome | None = None) -> Action:
        action.ended = now.timestamp()
        if outcome is not None:
            result = outcome.result()
            result.pop("spans")
            action.result = result
            action.spans = [asdict(s) for s in outcome.spans]
        self.store.save(action)
        return action

    def settle(self) -> None:
        """End what nobody will finish: an approval that never came, and an action whose server stopped half-way."""
        now = self.now()
        oldest = now.timestamp() - self.limits.stale_seconds
        for seen in self.store.open_actions():
            late = seen.state == WAITING and now.timestamp() >= seen.expires
            left = seen.state == STARTED and (seen.started or 0) < oldest
            fresh = seen.due is not None or seen.created >= oldest or seen.approved_since(oldest)
            never = seen.state == READY and not fresh
            if not late and not left and not never:
                continue
            with self.store.held():
                action = self.store.get(seen.id)
                if action is None or action.state != seen.state:
                    continue
                if late:
                    self._end(replace(action, state=EXPIRED), now)
                    self.audit("action_expired", {"user": action.user, "action": action.id, "tool": action.tool})
                    continue
                if never:
                    reason, no_span = "the server stopped before it was carried out", "nothing was done"
                    outcome = Outcome(FAILED, {"reason": reason}, no_span=no_span, consent=action.consent)
                else:
                    reason, no_span = "the server stopped while it was carried out", CANNOT_TELL
                    outcome = Outcome(UNKNOWN, {"reason": reason}, no_span=no_span, consent=action.consent)
                self._end(replace(action, state=STATE_OF[outcome.status]), now, outcome)
            by = BY_SCHEDULE if action.due is not None else BY_APPROVAL
            self.trace(action.id, outcome, now, 0.0, by)
        if now.timestamp() - self._purged > PURGE_EVERY_SECONDS:
            self._purged = now.timestamp()
            self.store.purge(self._purged)


def spans_of(action: Action) -> list[Span]:
    return [Span(**s) for s in action.spans]
