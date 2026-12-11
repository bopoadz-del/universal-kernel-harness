"""Ingest and catalogue: parse each file once into text and tables, keep a pointer to every cell and paragraph."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .types import check_data_class

SUPPORTED = {".csv", ".tsv", ".xlsx", ".xlsm", ".txt", ".md", ".pdf", ".json"}
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass
class Cell:
    value: object
    pointer: str


@dataclass
class Table:
    sheet: str
    columns: list[str]
    rows: list[list[Cell]]


@dataclass
class Paragraph:
    text: str
    pointer: str
    confidence: str = "high"  # "low" for text recognised from scanned pages


@dataclass
class ParsedFile:
    file_id: str
    path: str
    version: str
    kind: str
    tables: list[Table] = field(default_factory=list)
    paragraphs: list[Paragraph] = field(default_factory=list)


@dataclass
class CatalogueEntry:
    file_id: str
    path: str
    kind: str
    version: str
    owner: str
    readers: list[str]
    data_class: str
    sheets: list[dict]
    date_range: list[str] | None
    summary: str


@dataclass
class FileAccess:
    owner: str
    readers: list[str]  # user ids or group names ("group:finance"), "*" for everyone
    data_class: str = "internal"

    def __post_init__(self) -> None:
        if not isinstance(self.owner, str) or not self.owner:
            raise ValueError("owner must be a non-empty string")
        if not isinstance(self.readers, list) or not all(isinstance(r, str) for r in self.readers):
            raise ValueError("readers must be a list of strings")
        check_data_class(self.data_class)


def _validate_rules(rules: Any, where: str) -> dict[str, dict]:
    if not isinstance(rules, dict):
        raise ValueError(f"{where}: permissions must be an object of {{path or glob: {{owner, readers, data_class}}}}")
    for pattern, rule in rules.items():
        if not isinstance(rule, dict):
            raise ValueError(f"{where}: rule for {pattern!r} must be an object")
        extra = set(rule) - {"owner", "readers", "data_class"}
        if extra:
            raise ValueError(f"{where}: rule for {pattern!r} has unknown keys {sorted(extra)}")
        try:
            FileAccess(**rule)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{where}: rule for {pattern!r}: {exc}") from None
    return rules


class PermissionsManifest:
    """The company's existing permissions, exported once per ingest as JSON.

    Shape: {relative path or glob: {owner, readers, data_class}}.

    `rules` are the shipped (read-only) rules; `overlay` holds rules set at run time (uploads), which the harness
    saves in its state dir. Overlay rules win over shipped ones for the same path.
    """

    def __init__(self, rules: dict[str, dict], overlay: dict[str, dict] | None = None):
        self.rules = _validate_rules(rules, "permissions")
        self.overlay = _validate_rules(overlay or {}, "permissions overlay")

    @staticmethod
    def from_file(path: Path) -> PermissionsManifest:
        try:
            data = json.loads(Path(path).read_text())
        except ValueError as exc:
            raise ValueError(f"{path}: not valid JSON: {exc}") from None
        return PermissionsManifest(_validate_rules(data, str(path)))

    def access_for(self, rel_path: str) -> FileAccess | None:
        if rel_path in self.overlay:
            return FileAccess(**self.overlay[rel_path])
        if rel_path in self.rules:
            return FileAccess(**self.rules[rel_path])
        best: tuple[str, dict] | None = None
        for pattern, rule in self.rules.items():
            if Path(rel_path).match(pattern) and (best is None or len(pattern) > len(best[0])):
                best = (pattern, rule)
        return FileAccess(**best[1]) if best else None

    def set(self, rel_path: str, access: FileAccess) -> None:
        """Record a run-time rule (an upload). It goes to the overlay; shipped rules are never rewritten."""
        self.overlay[rel_path] = asdict(access)


def _fmt(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()[:10]
    return v


def _num(v: Any) -> Any:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if re.fullmatch(r"-?\d+(\.\d+)?", s):
            return float(s) if "." in s else int(s)
    return v


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def parse_file(path: Path, file_id: str, version: str) -> ParsedFile:
    ext = path.suffix.lower()
    pf = ParsedFile(file_id=file_id, path=str(path), version=version, kind=ext.lstrip("."))
    base = f"{file_id}@{version[:8]}"
    if ext in (".csv", ".tsv"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ","))
        pf.tables.append(_table("Sheet1", rows, base))
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        for ws in wb.worksheets:
            rows = [[_fmt(c) for c in r] for r in ws.iter_rows(values_only=True)]
            rows = [r for r in rows if any(c is not None and c != "" for c in r)]
            if rows:
                pf.tables.append(_table(ws.title, rows, base))
        wb.close()
    elif ext in (".txt", ".md"):
        _paragraphs(pf, path.read_text(encoding="utf-8", errors="replace"), base, "p")
    elif ext == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list) and data and all(isinstance(r, dict) for r in data):
            cols = list(dict.fromkeys(k for r in data for k in r))
            pf.tables.append(_table("records", [cols] + [[r.get(c) for c in cols] for r in data], base))
        else:
            _paragraphs(pf, json.dumps(data, indent=1), base, "p")
    elif ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        for n, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            _paragraphs(pf, text, base, f"page{n}")
    else:
        raise ValueError(f"unsupported file type {ext}")
    return pf


def _table(sheet: str, rows: list[list], base: str) -> Table:
    header = [str(c) if c is not None else _col_letter(i) for i, c in enumerate(rows[0])]
    out = []
    for r_i, row in enumerate(rows[1:], start=2):
        cells = []
        for c_i in range(len(header)):
            v = row[c_i] if c_i < len(row) else None
            cells.append(Cell(_num(_fmt(v)), f"{base}:{sheet}!{_col_letter(c_i)}{r_i}"))
        out.append(cells)
    return Table(sheet=sheet, columns=header, rows=out)


def _paragraphs(pf: ParsedFile, text: str, base: str, prefix: str) -> None:
    pos = 0
    for block in re.split(r"\n\s*\n", text):
        start = text.find(block, pos)
        pos = start + len(block)
        if block.strip():
            n = len(pf.paragraphs) + 1
            pf.paragraphs.append(Paragraph(block.strip(), f"{base}:{prefix}:{start}-{pos}#{n}"))


class Catalogue:
    def __init__(self, root: Path, manifest: PermissionsManifest, extra_roots: dict[str, Path] | None = None):
        """`root` holds the shipped files; each extra root is catalogued under its prefix (e.g. "uploads")."""
        self.root = Path(root)
        self.extra_roots = {k: Path(v) for k, v in (extra_roots or {}).items()}
        self.manifest = manifest
        self.entries: dict[str, CatalogueEntry] = {}
        self.parsed: dict[str, ParsedFile] = {}
        self.failures: dict[str, str] = {}

    @staticmethod
    def file_id_for(rel: str) -> str:
        # an identifier, not a security control; kept as sha1 so file ids stay stable across releases
        return "f_" + hashlib.sha1(rel.encode(), usedforsecurity=False).hexdigest()[:10]

    def ingest_all(self) -> None:
        for root in [self.root, *self.extra_roots.values()]:
            if not root.exists():
                continue
            for p in sorted(root.rglob("*")):
                if p.is_file() and not p.name.startswith("."):
                    self.ingest(p)

    def rel_path(self, path: Path) -> str:
        path = Path(path)
        for prefix, root in self.extra_roots.items():
            if path.is_relative_to(root):
                return str(Path(prefix) / path.relative_to(root))
        return str(path.relative_to(self.root))

    def ingest(self, path: Path) -> CatalogueEntry | None:
        rel = self.rel_path(path)
        if path.suffix.lower() not in SUPPORTED:
            self.failures[rel] = f"unsupported file type {path.suffix or '(none)'}"
            return None
        access = self.manifest.access_for(rel)
        if access is None:
            self.failures[rel] = "no permissions entry; file not published to anyone"
            return None
        version = hashlib.sha256(path.read_bytes()).hexdigest()
        fid = self.file_id_for(rel)
        if fid in self.entries and self.entries[fid].version == version:
            self._apply_access(fid, access)
            return self.entries[fid]
        try:
            pf = parse_file(path, fid, version)
        except Exception as exc:  # noqa: BLE001 - any parser failure is listed for the admin, never silently skipped
            self.failures[rel] = f"parse failed: {exc}"
            return None
        self.failures.pop(rel, None)
        self.parsed[fid] = pf
        entry = CatalogueEntry(
            file_id=fid,
            path=rel,
            kind=pf.kind,
            version=version,
            owner=access.owner,
            readers=list(access.readers),
            data_class=access.data_class,
            sheets=[{"sheet": t.sheet, "columns": t.columns, "rows": len(t.rows)} for t in pf.tables],
            date_range=_date_range(pf),
            summary=_summary(pf),
        )
        self.entries[fid] = entry
        return entry

    def _apply_access(self, fid: str, access: FileAccess) -> None:
        e = self.entries[fid]
        e.owner, e.readers, e.data_class = access.owner, list(access.readers), access.data_class

    def can_read(self, file_id: str, user_id: str, groups: set[str]) -> bool:
        e = self.entries.get(file_id)
        if not e:
            return False
        principals = {user_id, "*"} | {f"group:{g}" for g in groups}
        return e.owner == user_id or bool(principals & set(e.readers))

    def permitted(self, user_id: str, groups: set[str]) -> set[str]:
        return {fid for fid in self.entries if self.can_read(fid, user_id, groups)}

    def query(self, text: str, permitted: set[str], limit: int = 8) -> list[dict]:
        terms = [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1]
        scored = []
        for fid in permitted:
            e = self.entries[fid]
            hay = " ".join([e.path, e.summary, json.dumps(e.sheets)]).lower()
            score = sum(hay.count(t) for t in terms)
            if score or not terms:
                scored.append((score, e))
        scored.sort(key=lambda x: (-x[0], x[1].path))
        return [
            {
                "file_id": e.file_id,
                "path": e.path,
                "kind": e.kind,
                "sheets": e.sheets,
                "date_range": e.date_range,
                "summary": e.summary[:300],
                "owner": e.owner,
            }
            for _, e in scored[:limit]
        ]


def _date_range(pf: ParsedFile) -> list[str] | None:
    dates = []
    for t in pf.tables:
        for row in t.rows:
            for c in row:
                if isinstance(c.value, str) and _ISO.match(c.value):
                    dates.append(c.value[:10])
    return [min(dates), max(dates)] if dates else None


def _summary(pf: ParsedFile) -> str:
    parts = []
    for t in pf.tables:
        parts.append(f"{t.sheet}: columns {', '.join(t.columns)} ({len(t.rows)} rows)")
    if pf.paragraphs:
        parts.append(" ".join(p.text for p in pf.paragraphs[:3])[:400])
    return " | ".join(parts)
