"""The contract every tool of kharness/doors.py keeps, whatever provider stands behind it.

A result is one object: a ``status``, then either ``spans`` (each cell written or read, each message taken in, with the
pointer an answer cites) or ``no_span``, the reason there is none, and the tool's own declared fields. Statuses:

- OK           it happened, and the result says what,
- DENIED       a policy said no: the destination, the user's rights, a data class, or consent that is missing,
- UNSUPPORTED  there is nothing to do it with: no provider, or a setting that is missing (named in ``reason``),
- INVALID      the arguments cannot be carried out,
- FAILED       it was tried and did not happen,
- UNKNOWN      it was tried and nobody can tell whether it happened; it is never tried again by itself.

Only OK means that it happened. An execution leaves one trace event (`trace_event`): the call, its arguments, its
result, when it ran and for how long, and the consent it ran under.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

OK, DENIED, UNSUPPORTED = "OK", "DENIED", "UNSUPPORTED"
INVALID, FAILED, UNKNOWN = "INVALID", "FAILED", "UNKNOWN"
STATUSES = (OK, DENIED, UNSUPPORTED, INVALID, FAILED, UNKNOWN)

ROW, MESSAGE = "row", "message"
SPAN_KINDS = (ROW, MESSAGE)

# who set an execution going: the model's own call, the user's approval, or the clock
BY_MODEL, BY_APPROVAL, BY_SCHEDULE = "model", "approval", "schedule"
TRACE_RESULT_CHARS = 2000
SECONDS_DECIMALS = 4
TRACE_FIELDS = ("call", "tool", "arguments", "status", "result", "at", "seconds", "consent", "by")

NOT_OUTWARD = {"decision": "not_applicable"}  # the consent entry of a tool that sends nothing out


@dataclass(frozen=True)
class Span:
    """One value an answer may cite: a cell of a row, or the body of a message."""

    pointer: str
    kind: str
    value: object
    source: dict[str, Any]  # where it stands, in the user's words: the sheet, row and column, or the sender and time
    label: str | None = None  # the column's name, from which the exit check reads a unit

    def view(self) -> dict[str, Any]:
        return {"pointer": self.pointer, "kind": self.kind, "value": self.value, **self.source}


@dataclass
class Outcome:
    """What a tool did: its result for the model, the spans behind it, and the consent it ran under."""

    status: str
    fields: dict[str, Any] = field(default_factory=dict)
    spans: list[Span] = field(default_factory=list)
    no_span: str = ""
    consent: dict[str, Any] = field(default_factory=lambda: dict(NOT_OUTWARD))

    @property
    def ok(self) -> bool:
        return self.status == OK

    def result(self) -> dict[str, Any]:
        if self.status not in STATUSES:
            raise ValueError(f"{self.status!r} is no status of the contract")
        if bool(self.spans) == bool(self.no_span):
            raise ValueError("a result has spans, or the reason it has none, and never both")
        proof: dict[str, Any] = {"spans": [s.view() for s in self.spans]}
        return {"status": self.status, **self.fields, **proof} | ({"no_span": self.no_span} if self.no_span else {})


class Refusal(Exception):
    """Nothing was done, for the reason given: how every tool of the contract says no."""

    def __init__(self, status: str, reason: str, consent: dict[str, Any] | None = None, **fields: Any) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.consent = consent
        self.fields = fields

    def outcome(self) -> Outcome:
        fields = {"reason": self.reason, **self.fields}
        return Outcome(self.status, fields, no_span="nothing was done", consent=self.consent or dict(NOT_OUTWARD))


def trace_event(
    call: str,
    tool: str,
    arguments: dict[str, Any],
    outcome: Outcome,
    at: datetime,
    seconds: float,
    by: str,
    **about: Any,
) -> dict[str, Any]:
    """One execution as it is kept: in the turn's own trace and, for good, in the audit log."""
    return {
        "call": call,
        "tool": tool,
        "arguments": arguments,
        "status": outcome.status,
        "result": json.dumps(outcome.result(), default=str, ensure_ascii=False)[:TRACE_RESULT_CHARS],
        "at": at.isoformat(),
        "seconds": round(seconds, SECONDS_DECIMALS),
        "consent": outcome.consent,
        "by": by,
        **about,
    }


def names(items: Iterable[str]) -> str:
    """Names for a reason, or the word that there is none."""
    return ", ".join(sorted(items)) or "none"
