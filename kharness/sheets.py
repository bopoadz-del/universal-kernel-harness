"""Typed rows in and out of the spreadsheets a config names, whatever service holds them (kharness/providers).

A sheet of the config has a name, a target only its provider understands, and its columns in order, each with a type.
Nothing else is reachable. The header is read before every use and must say what the config says, so a sheet somebody
rearranged is refused instead of being written into the wrong column.

``write_sheet`` is an outward action (kharness/egress.py) that always asks: its user is shown each cell as it is and as
it would be. A changed row must still read as it was shown when the write is carried out. What was written is read
back, and those cells are the spans an answer may cite.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any

from .contract import DENIED, INVALID, OK, ROW, Outcome, Refusal, Span, names
from .egress import DEVICE, USER, Caller, EgressDoor, Plan, digest_of
from .people import User
from .providers.base import CellValue, ReadFailed, SheetProvider

TEXT, NUMBER, DATE, BOOLEAN = "text", "number", "date", "boolean"
COLUMN_TYPES = (TEXT, NUMBER, DATE, BOOLEAN)
HEADER_ROW = 1
MAX_READ_ROWS = 200
MAX_CELL_CHARS = 500
SOURCE = "sheet:"  # before a sheet's name, where it stands among the files behind an answer, a memory or an action


@dataclass(frozen=True)
class Column:
    name: str
    type: str


@dataclass(frozen=True)
class Sheet:
    name: str
    target: str
    columns: tuple[Column, ...]
    groups: frozenset[str]  # who may read and write it; empty: every user
    data_class: str

    @property
    def source(self) -> str:
        return SOURCE + self.name

    def open_to(self, user: User) -> bool:
        return not self.groups or bool(self.groups & user.groups)

    def layout(self) -> str:
        """What an approved change stands on: which sheet it is, and its columns in their order."""
        return digest_of(self.target, self.about())

    def index(self, column: str) -> int:
        for i, c in enumerate(self.columns):
            if c.name == column:
                return i
        raise Refusal(INVALID, f"sheet {self.name} has no column {column!r}; columns: {names(self.names())}")

    def names(self) -> list[str]:
        return [c.name for c in self.columns]

    def about(self) -> list[dict[str, str]]:
        return [{"name": c.name, "type": c.type} for c in self.columns]


class SheetDoor(EgressDoor):
    tool = "write_sheet"

    def __init__(
        self, provider: SheetProvider, sheets: list[Sheet], consent: str, data_classes: frozenset[str]
    ) -> None:
        if consent not in (USER, DEVICE):
            raise ValueError("a sheet is never written before its user has seen the change")
        self.provider = provider
        self.sheets = {s.name: s for s in sheets}
        self.consent = consent
        self.data_classes = data_classes

    def allowed(self, user: User) -> list[Sheet]:
        return [s for s in self.sheets.values() if s.open_to(user)]

    def sheet(self, user: User, name: str) -> Sheet:
        allowed = {s.name: s for s in self.allowed(user)}
        if name not in allowed:
            raise Refusal(DENIED, f"{name!r} is not an allowed sheet; allowed: {names(allowed)}")
        return allowed[name]

    # ---------- reading ----------
    def _check_header(self, sheet: Sheet) -> None:
        found = self.provider.rows(sheet.target, HEADER_ROW, 1, len(sheet.columns))
        header = found[0] if found else []
        if header != sheet.names():
            raise Refusal(DENIED, f"the header of sheet {sheet.name} is {header}, and the config says {sheet.names()}")

    def read(self, sheet: Sheet, first: int, count: int) -> list[Span]:
        if first <= HEADER_ROW or not 1 <= count <= MAX_READ_ROWS:
            raise Refusal(INVALID, f"first_row starts at {HEADER_ROW + 1} and limit is 1 to {MAX_READ_ROWS}")
        self._check_header(sheet)
        rows = self.provider.rows(sheet.target, first, count, len(sheet.columns))
        return [s for i, row in enumerate(rows) for s in cell_spans(sheet, first + i, dict(enumerate(row)))]

    def _row(self, sheet: Sheet, row: int) -> list[CellValue]:
        found = self.provider.rows(sheet.target, row, 1, len(sheet.columns))
        return found[0] if found else [None] * len(sheet.columns)

    def now(self, user: User, name: str, row: int, columns: list[str]) -> list[Span]:
        """These cells of a row written earlier, as they stand now and only for whoever may still read the sheet."""
        sheet = self.sheet(user, name)
        wanted = [sheet.index(c) for c in columns]
        self._check_header(sheet)
        values = self._row(sheet, row)
        return cell_spans(sheet, row, {i: values[i] for i in wanted})

    # ---------- writing ----------
    def plan(self, who: Caller, arguments: dict[str, Any]) -> Plan:
        sheet = self.sheet(who.user, arguments["sheet"])
        row: int | None = arguments.get("row")
        if row is not None and row <= HEADER_ROW:
            raise Refusal(INVALID, f"row {row} is no data row; {HEADER_ROW + 1} is the first below the header")
        cells: dict[int, CellValue] = {}
        for given in arguments["cells"]:
            i = sheet.index(given["column"])
            if i in cells:
                raise Refusal(INVALID, f"column {given['column']} is given twice")
            cells[i] = self._value(who, sheet.columns[i], given)
        if not cells:
            raise Refusal(INVALID, "cells is empty: there is nothing to write")
        who.take_on(sheet.data_class, sheet.source)  # the row as it is now is part of what comes back to the model
        self._check_header(sheet)
        before = self._row(sheet, row) if row is not None else None
        if before is not None and all(v is None for v in before):
            raise Refusal(INVALID, f"row {row} of sheet {sheet.name} is empty; leave row out to add a new one")
        changes = [
            {"column": sheet.columns[i].name, "before": before[i] if before else None, "after": v}
            for i, v in sorted(cells.items())
        ]
        checked = {
            "sheet": sheet.name,
            "layout": sheet.layout(),
            "row": row,
            "cells": [[i, v] for i, v in sorted(cells.items())],
        }
        return Plan(
            checked | {"before": before},
            {"sheet": sheet.name, "row": row if row is not None else "new row", "changes": changes},
        )

    @staticmethod
    def _value(who: Caller, column: Column, given: dict[str, Any]) -> CellValue:
        kinds = [k for k in COLUMN_TYPES if k in given]
        if kinds != [column.type]:
            raise Refusal(INVALID, f"column {column.name} takes exactly one {column.type}; given: {names(kinds)}")
        value = given[column.type]
        if column.type == NUMBER:
            if not _finite(value):
                raise Refusal(INVALID, f"column {column.name}: {value} is no number a sheet can hold")
            who.check_number(value, given.get("source"))
            return value
        if "source" in given:
            raise Refusal(INVALID, f"column {column.name}: only a number takes a source")
        if column.type == DATE:
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError:
                raise Refusal(INVALID, f"column {column.name}: {value!r} is no date (YYYY-MM-DD)") from None
        if column.type == TEXT:
            text = who.checked_text(value)
            if not text or len(text) > MAX_CELL_CHARS or not text.isprintable():
                raise Refusal(INVALID, f"column {column.name} takes one line of 1 to {MAX_CELL_CHARS} characters")
            return text
        return bool(value)

    def recheck(self, user: User, arguments: dict[str, Any]) -> None:
        sheet = self.sheet(user, arguments["sheet"])
        if sheet.layout() != arguments["layout"]:  # the cells of a change are kept by the place of their column
            raise Refusal(DENIED, f"the config of sheet {sheet.name} changed after its user was shown the change")
        self._check_header(sheet)
        row = arguments["row"]
        if row is not None and self._row(sheet, row) != arguments["before"]:
            raise Refusal(DENIED, f"row {row} of sheet {sheet.name} changed after its user was shown the change")

    def execute(self, arguments: dict[str, Any]) -> Outcome:
        sheet = self.sheets[arguments["sheet"]]
        cells: dict[int, CellValue] = dict(arguments["cells"])
        row: int | None = arguments["row"]
        if row is None:
            row = self.provider.append(sheet.target, [cells.get(i) for i in range(len(sheet.columns))])
        else:
            self.provider.change(sheet.target, row, cells)
        done = {"sheet": sheet.name, "row": row}
        try:
            now = self._row(sheet, row)
        except ReadFailed as exc:
            return Outcome(OK, done, no_span=f"written, but it could not be read back: {exc}")
        wrong = [sheet.columns[i].name for i, v in cells.items() if now[i] != v]
        if wrong:
            return Outcome(OK, done, no_span=f"written, but these columns read otherwise now: {names(wrong)}")
        return Outcome(OK, done, spans=cell_spans(sheet, row, {i: now[i] for i in cells}))


def _finite(value: float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:  # a whole number longer than any a sheet holds
        return False


def cell_spans(sheet: Sheet, row: int, cells: dict[int, CellValue]) -> list[Span]:
    """A span for each filled cell of a row."""
    return [
        Span(
            f"{sheet.name}!{row}:{sheet.columns[i].name}",
            ROW,
            value,
            {"sheet": sheet.name, "row": row, "column": sheet.columns[i].name},
            sheet.columns[i].name,
        )
        for i, value in cells.items()
        if value is not None
    ]
