"""Per-user session sandbox: read-only tools over the files that user may read.

Every value returned carries its pointer.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import regex

from .catalogue import Catalogue, ParsedFile
from .contract import Span

MAX_ROWS = 200
MAX_HITS = 100
MAX_PATTERN_CHARS = 300  # a search pattern comes from the model: keep it short
GREP_SECONDS = 2.0  # wall-clock budget for one grep call, across every file it searches


class SandboxError(Exception):
    pass


@dataclass
class Evidence:
    """Every value the model was shown, keyed by pointer. Exit checks verify figures against this."""

    values: dict[str, object] = field(default_factory=dict)
    files: set[str] = field(default_factory=set)
    # the column header of each table cell the model was shown: the exit check reads a ratio or percent unit from it
    labels: dict[str, str] = field(default_factory=dict)
    # cells displayed as a percent (XLSX percent number format, or "%" in the column header): they store the fraction
    percent_format: set[str] = field(default_factory=set)
    # what stands outside the files, by pointer: the source shown for a sheet's cell or a received message
    spans: dict[str, dict] = field(default_factory=dict)

    def record(
        self, pointer: str, value: object, file_id: str, label: str | None = None, percent_format: bool = False
    ) -> None:
        self.values[pointer] = value
        self.files.add(file_id)
        if label is not None:
            self.labels[pointer] = label
        if percent_format:
            self.percent_format.add(pointer)

    def record_span(self, span: Span) -> None:
        self.values[span.pointer] = span.value
        self.spans[span.pointer] = {**span.source, "kind": span.kind, "pointer": span.pointer}
        if span.label is not None:
            self.labels[span.pointer] = span.label


class Sandbox:
    def __init__(self, catalogue: Catalogue, user_id: str, groups: set[str], admin: bool = False):
        self.catalogue = catalogue
        self.user_id = user_id
        self.groups = groups
        self.admin = admin
        self.permitted = catalogue.permitted(user_id, groups, admin)
        self.evidence = Evidence()
        self.data_classes: set[str] = set()
        self.opened: set[str] = set()  # files the model opened by id, or was shown a summary of

    def files(self) -> set[str]:
        """Every file whose content stands behind what the model was shown.

        A file the model named counts even when it gave no cell: that it has no such row, or its column names, is its
        content too. A search over everything counts the files it found something in.
        """
        return self.evidence.files | self.opened

    def _file(self, file_id: str, named: bool = True) -> ParsedFile:
        # a file the user may not read does not exist from the model's point of view
        if file_id not in self.permitted:
            raise SandboxError(f"no such file {file_id!r}")
        with self.catalogue.lock:  # the entry and its parse must come from the same ingest
            entry, pf = self.catalogue.entries.get(file_id), self.catalogue.parsed.get(file_id)
        if entry is None or pf is None:  # deleted while this question was being answered
            raise SandboxError(f"no such file {file_id!r}")
        self.data_classes.add(entry.data_class)
        if named:
            self.opened.add(file_id)
        return pf

    def recall(self, pointer: str) -> None:
        """Read one value of a file again, by a pointer kept from an earlier turn, as it is now."""
        file_id = pointer.split("@", 1)[0]
        pf = self._file(file_id)
        for t in pf.tables:
            for row in t.rows:
                for col, c in zip(t.columns, row, strict=True):
                    if c.pointer == pointer:
                        self.evidence.record(pointer, c.value, file_id, col, c.percent_format)
                        return
        for p in pf.paragraphs:
            if p.pointer == pointer:
                self.evidence.record(pointer, p.text, file_id)
                return
        raise SandboxError(f"{pointer!r} is not in the file any more")

    def catalogue_query(self, text: str, limit: int = 8) -> list[dict]:
        with self.catalogue.lock:  # no file is deleted between a hit and the record of its data class
            hits = self.catalogue.query(text, self.permitted, limit)
            for e in self.catalogue.entries_for(h["file_id"] for h in hits):
                self.opened.add(e.file_id)
                self.data_classes.add(e.data_class)
        return hits

    def list_files(self) -> list[dict]:
        entries = self.catalogue.entries_for(self.permitted)
        return [{"file_id": e.file_id, "path": e.path, "kind": e.kind} for e in entries]

    def grep(
        self, pattern: str, file_ids: list[str] | None = None, ignore_case: bool = True, seconds: float = GREP_SECONDS
    ) -> list[dict]:
        """Search cell values and paragraphs with a model-supplied regular expression.

        The pattern is length-capped and every match runs under a timeout drawn from one budget for the whole call
        (the `regex` engine checks the timeout while it backtracks), so a catastrophic pattern ends in a clean
        SandboxError instead of freezing the process.
        """
        if not isinstance(pattern, str) or not pattern:
            raise SandboxError("pattern must be a non-empty string")
        if len(pattern) > MAX_PATTERN_CHARS:
            raise SandboxError(f"pattern is longer than {MAX_PATTERN_CHARS} characters")
        try:
            rx = regex.compile(pattern, regex.IGNORECASE if ignore_case else 0)
        except (regex.error, OverflowError, RecursionError, ValueError) as exc:
            raise SandboxError(f"bad pattern: {exc}") from None
        deadline = time.monotonic() + seconds

        def search(text: str) -> bool:
            left = deadline - time.monotonic()
            if left <= 0:
                raise SandboxError(f"search took longer than {seconds:g}s; use a simpler pattern or fewer files")
            try:
                return rx.search(text, timeout=left) is not None
            except TimeoutError:
                raise SandboxError(
                    f"search took longer than {seconds:g}s; use a simpler pattern or fewer files"
                ) from None

        out: list[dict] = []
        for fid in file_ids or sorted(self.permitted):
            try:
                pf = self._file(fid, named=bool(file_ids))
            except SandboxError:
                if file_ids:
                    raise
                continue  # a search of every file goes on without one deleted since the question began
            for t in pf.tables:
                for row in t.rows:
                    for col, c in zip(t.columns, row, strict=True):
                        if c.value is not None and search(str(c.value)):
                            out.append(
                                {
                                    "file_id": fid,
                                    "sheet": t.sheet,
                                    "column": col,
                                    "value": c.value,
                                    "pointer": c.pointer,
                                }
                            )
                            self.evidence.record(c.pointer, c.value, fid, col, c.percent_format)
                            if len(out) >= MAX_HITS:
                                return out
            for p in pf.paragraphs:
                if search(p.text):
                    out.append({"file_id": fid, "text": p.text[:500], "pointer": p.pointer})
                    self.evidence.record(p.pointer, p.text, fid)
                    if len(out) >= MAX_HITS:
                        return out
        return out

    def read_rows(
        self,
        file_id: str,
        sheet: str | None = None,
        where: dict | None = None,
        columns: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict:
        pf = self._file(file_id)
        tables = [t for t in pf.tables if sheet in (None, t.sheet)]
        if not tables:
            raise SandboxError(f"no sheet {sheet!r} in {file_id}")
        t = tables[0]
        cols = columns or t.columns
        bad = [c for c in cols + list((where or {}).keys()) if c not in t.columns]
        if bad:
            raise SandboxError(f"unknown columns {bad}; available: {t.columns}")
        idx = {c: t.columns.index(c) for c in t.columns}
        rows: list[dict] = []
        matched = 0
        for row in t.rows:
            if where and any(
                str(row[idx[k]].value).strip().lower() != str(v).strip().lower() for k, v in where.items()
            ):
                continue
            matched += 1
            if matched <= offset:
                continue
            if len(rows) >= min(limit, MAX_ROWS):
                continue
            rec = {}
            for c in cols:
                cell = row[idx[c]]
                rec[c] = {"value": cell.value, "pointer": cell.pointer}
                if cell.percent_format:
                    rec[c]["display"] = "percent"  # the cell stores a fraction shown as value * 100 %
                self.evidence.record(cell.pointer, cell.value, file_id, c, cell.percent_format)
            rows.append(rec)
        return {"file_id": file_id, "sheet": t.sheet, "columns": cols, "rows": rows, "matched": matched}

    def read_span(self, file_id: str, start: int = 1, count: int = 5) -> dict:
        pf = self._file(file_id)
        if not pf.paragraphs:
            why = "; ".join(pf.warnings) if pf.warnings else "use read_rows"
            raise SandboxError(f"{file_id} has no text paragraphs: {why}")
        sel = pf.paragraphs[max(start - 1, 0) : max(start - 1, 0) + min(count, 50)]
        for p in sel:
            self.evidence.record(p.pointer, p.text, file_id)
        out: dict = {
            "file_id": file_id,
            "total_paragraphs": len(pf.paragraphs),
            "paragraphs": [{"text": p.text, "pointer": p.pointer} for p in sel],
        }
        if pf.warnings:
            out["warnings"] = pf.warnings
        return out
