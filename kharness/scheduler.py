"""The clock: scheduled steps carried out by code when they are due. No model has a part in it.

A step is an action (kharness/egress.py) with a time, kept in a file of its own, so it outlives a restart. Its id is
made from its user, chat, tool, arguments and time: asking for the same step again finds the one already there, and
whoever carries it out first is the only one.

What is retried is looking, never doing: when the checks before a step cannot be made (a sheet that does not answer),
nothing was done and it is tried again later, up to ``max_attempts``. A step that has started is never started again.
A step the server slept through is still carried out up to ``max_late_seconds`` after its time, then it is missed.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from .contract import BY_SCHEDULE, INVALID, OK, Outcome, Refusal
from .doors import REMIND
from .egress import FAILED_STATE, MISSED, NO_CONSENT, READY, Action, Caller, Egress, EgressDoor, Plan
from .people import User
from .providers.base import ReadFailed
from .types import DATA_CLASSES

log = logging.getLogger("kharness.scheduler")
MAX_REMINDER_CHARS = 1000


@dataclass(frozen=True)
class ScheduleRules:
    poll_seconds: float = 5.0
    max_attempts: int = 3
    retry_seconds: float = 60.0  # doubled after each failed try
    max_late_seconds: float = 86_400.0


class ReminderDoor(EgressDoor):
    """A reminder goes to nobody but the user who asked for it, on their own page, so it needs no consent."""

    tool = REMIND
    consent = NO_CONSENT
    data_classes = frozenset(DATA_CLASSES)

    def plan(self, who: Caller, arguments: dict[str, Any]) -> Plan:
        text = who.checked_text(arguments["text"])
        if not text or len(text) > MAX_REMINDER_CHARS:
            raise Refusal(INVALID, f"a reminder holds 1 to {MAX_REMINDER_CHARS} characters")
        return Plan({"text": text}, {"text": text})

    def recheck(self, user: User, arguments: dict[str, Any]) -> None:
        return None  # its user and their files are checked for every action (Egress._recheck)

    def execute(self, arguments: dict[str, Any]) -> Outcome:
        return Outcome(OK, {"text": arguments["text"]}, no_span="a reminder is no source for a figure")


class Scheduler:
    def __init__(self, egress: Egress, rules: ScheduleRules, now: Callable[[], datetime]) -> None:
        self.egress = egress
        self.rules = rules
        self.now = now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_due(self) -> list[str]:
        """Carry out every step whose time has come. Returns the ids of those that ended now."""
        self.egress.settle()
        now = self.now().timestamp()
        due = [
            a
            for a in self.egress.store.open_actions()
            if a.state == READY and a.due is not None and max(a.due, a.next_try) <= now
        ]
        return [a.id for a in sorted(due, key=lambda a: (a.due, a.id)) if self._run(a, now)]

    def _run(self, action: Action, now: float) -> bool:
        if action.due is not None and now - action.due > self.rules.max_late_seconds:
            reason = f"nothing ran it within {self.rules.max_late_seconds:g} seconds of its time"
            return self.egress.give_up(action.id, MISSED, reason)
        try:
            return self.egress.carry_out(action.id, BY_SCHEDULE) is not None
        except ReadFailed as exc:
            return self._later(action, now, str(exc))
        except Exception as exc:  # one step's trouble never holds up the steps after it
            log.exception("a step failed in a way nobody expected", extra={"action": action.id})
            return self._later(action, now, f"the server failed while it checked it ({type(exc).__name__})")

    def _later(self, action: Action, now: float, why: str) -> bool:
        tried = action.attempts + 1
        if tried >= self.rules.max_attempts:
            return self.egress.give_up(action.id, FAILED_STATE, f"nothing was done after {tried} tries: {why}")
        wait = self.rules.retry_seconds * 2**action.attempts
        log.warning("a step could not be checked; trying again", extra={"action": action.id, "try": tried, "in": wait})
        store = self.egress.store
        with store.held():
            current = store.get(action.id)
            if current is not None and current.state == READY:
                store.save(replace(current, attempts=tried, next_try=now + wait))
        return False

    # ---------- the thread of a running server ----------
    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the scheduler already runs")
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="kharness-scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due()
            except Exception:
                log.exception("a round of the scheduler failed")
            self._stop.wait(self.rules.poll_seconds)
