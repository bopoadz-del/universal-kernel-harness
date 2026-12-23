"""Ingest and catalogue: parse each file once into text and tables, keep a pointer to every cell and paragraph."""

from __future__ import annotations

import codecs
import csv
import fnmatch
import hashlib
import io
import json
import os
import re
import threading
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .types import DATA_CLASSES, check_data_class

SUPPORTED = {".csv", ".tsv", ".xlsx", ".xlsm", ".txt", ".md", ".pdf", ".json"}
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")


@dataclass
class Cell:
    value: object
    pointer: str
    # displayed as a percent: the cell stores a fraction (0.25) that its sheet shows as 25%. Set for a number whose
    # XLSX number format scales by 100 (a % outside quotes), or whose column header holds a "%" marker
    percent_format: bool = False


@dataclass
class Table:
    sheet: str
    columns: list[str]
    rows: list[list[Cell]]


@dataclass
class Paragraph:
    text: str
    pointer: str


@dataclass
class ParsedFile:
    file_id: str
    path: str
    version: str
    kind: str
    tables: list[Table] = field(default_factory=list)
    paragraphs: list[Paragraph] = field(default_factory=list)
    # what parsing could not read, e.g. PDF pages with no text layer (scans): shown with the file, never guessed at
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ParseLimits:
    """Caps a file must stay under before it is parsed in full; a file over a cap is refused and listed."""

    max_cells: int = 2_000_000  # spreadsheet cells read, across every sheet
    max_pages: int = 2_000  # PDF pages
    max_unzipped_bytes: int = 512 * 1024 * 1024  # the uncompressed size of an XLSX archive's members


class FileTooLarge(ValueError):
    pass


class UnreadableFile(ValueError):
    """An upload that cannot be read (unknown type, damaged, over a cap): it is refused and nothing stored changes."""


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
    warnings: list[str] = field(default_factory=list)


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
        try:
            _Pattern.parse(pattern)
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from None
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


UPLOADS = "uploads"
INCOMING = ".incoming-"  # an upload being read, before it takes its place
ADMIN_PRINCIPAL = "role:admin"  # held by admin users; the only reader of a file no rule covers
_GLOB_CHARS = set("*?[")


def _is_glob(segment: str) -> bool:
    return bool(_GLOB_CHARS & set(segment))


@dataclass(frozen=True)
class _Pattern:
    """A permissions key, anchored at the data root, that covers every file below the folder it names.

    - ``hr/``, ``hr/*``, ``hr/**`` and the bare folder name ``hr``: every file under ``hr/``, at any depth.
    - ``*`` and ``**``: every file.
    - ``finance/*.csv``: files named ``*.csv`` anywhere under ``finance/``.
    - ``hr/salaries.csv`` (no wildcard): that file exactly (and, if it names a folder, every file under it).
    Folder segments may hold wildcards (``*/reports/*``); ``**`` in a folder part matches any number of folders.
    """

    raw: str
    dirs: tuple[str, ...]
    name: str  # file-name pattern ("*" for a folder rule)
    literal: bool  # no wildcard anywhere and no trailing slash: an exact path

    @staticmethod
    def parse(raw: str) -> _Pattern:
        text = raw.strip().replace("\\", "/")
        if not text or text.startswith("/") or any(seg in ("", ".", "..") for seg in text.rstrip("/").split("/")):
            raise ValueError(f"{raw!r} is not a relative path, folder or glob")
        folder = text.endswith("/")
        parts = text.rstrip("/").split("/")
        if folder:
            return _Pattern(raw, tuple(parts), "*", False)
        if parts[-1] == "**":
            return _Pattern(raw, tuple(parts[:-1]), "*", False)
        literal = not any(_is_glob(p) for p in parts)
        return _Pattern(raw, tuple(parts[:-1]), parts[-1], literal)

    def _dirs_match(self, dirs: tuple[str, ...]) -> bool:
        """True when the pattern's folder part matches a leading run of `dirs` (descendants are covered)."""

        def go(pi: int, di: int) -> bool:
            if pi == len(self.dirs):
                return True
            seg = self.dirs[pi]
            if seg == "**":
                return any(go(pi + 1, k) for k in range(di, len(dirs) + 1))
            return di < len(dirs) and fnmatch.fnmatchcase(dirs[di], seg) and go(pi + 1, di + 1)

        return go(0, 0)

    def literal_prefix(self) -> int:
        """How many leading folder segments are plain names (no wildcard): the rule's literal path prefix."""
        n = 0
        for d in self.dirs:
            if _is_glob(d):
                break
            n += 1
        return n

    def specificity(self, rel: str) -> tuple[int, ...] | None:
        """None when the pattern does not cover `rel`; else a rank where a higher tuple is more specific.

        (2, ...) an exact file path; else (1, literal prefix, folder depth, literal folders, literal name chars):
        a longer literal folder prefix wins over any wildcard rule however deep; among equal prefixes the deeper
        rule wins, then the one with more literal folders, then the one whose file-name pattern is more literal.
        """
        parts = tuple(rel.split("/"))
        if self.literal:
            full = "/".join((*self.dirs, self.name))
            if rel == full:
                return (2, len(parts), len(parts), len(parts), len(full))
            if rel.startswith(full + "/"):  # the literal names a folder: a folder rule for it
                n = len(full.split("/"))
                return (1, n, n, n, 0)
            return None
        if not self._dirs_match(parts[:-1]) or not fnmatch.fnmatchcase(parts[-1], self.name):
            return None
        depth = sum(1 for d in self.dirs if d != "**")
        literal_dirs = sum(1 for d in self.dirs if not _is_glob(d))
        literal_chars = sum(1 for ch in self.name if ch not in _GLOB_CHARS)
        return (1, self.literal_prefix(), depth, literal_dirs, literal_chars)


class PermissionsManifest:
    """The company's existing permissions, exported once per ingest as JSON.

    Shape: {relative path, folder or glob: {owner, readers, data_class}}. Every key is relative to the files
    folder (``<data_dir>/files``) and covers the files below the folder it names, at any depth (see ``_Pattern``).
    For a file, exactly one precedence order decides which rule applies:

    1. an exact file path beats every other rule;
    2. otherwise the rule with the longer literal folder prefix wins (``hr/`` has prefix ``hr``; ``*/reports/`` has
       none), so a plain folder rule always beats a wildcard rule, however deep the wildcard rule reaches;
    3. among equal literal prefixes, the deeper rule wins (more folder segments), then the one with more literal
       folders, then the one whose file-name pattern has more literal characters (``hr/*.csv`` beats ``hr/``);
    4. rules that still tie are combined into the most restrictive outcome: only readers that every tied rule
       allows (``*`` allows everyone), and the highest data class among them.

    A file no rule covers is readable by admins only (deny by default).

    `rules` are the shipped (read-only) rules; `overlay` holds rules set at run time (uploads), which the harness
    saves in its state dir. Files under ``uploads/`` are governed by the overlay only, never by shipped globs, and
    an overlay rule wins over a shipped one for the same path.
    """

    def __init__(self, rules: dict[str, dict], overlay: dict[str, dict] | None = None):
        self.rules = _validate_rules(rules, "permissions")
        self.overlay = _validate_rules(overlay or {}, "permissions overlay")
        self._shipped = [(_Pattern.parse(k), v) for k, v in self.rules.items()]

    @staticmethod
    def from_file(path: Path) -> PermissionsManifest:
        try:
            data = json.loads(Path(path).read_text())
        except ValueError as exc:
            raise ValueError(f"{path}: not valid JSON: {exc}") from None
        return PermissionsManifest(_validate_rules(data, str(path)))

    def access_for(self, rel_path: str) -> FileAccess | None:
        """The access rule for a file, or None when no rule covers it (then only admins may read it)."""
        rel = rel_path.replace("\\", "/")
        if rel in self.overlay:
            return FileAccess(**self.overlay[rel])
        if rel == UPLOADS or rel.startswith(UPLOADS + "/"):
            return None
        best: tuple[int, ...] | None = None
        winners: list[dict] = []
        for pattern, rule in self._shipped:
            rank = pattern.specificity(rel)
            if rank is None:
                continue
            if best is None or rank > best:
                best, winners = rank, [rule]
            elif rank == best:
                winners.append(rule)
        if not winners:
            return None
        if len(winners) == 1:
            return FileAccess(**winners[0])
        return strictest([FileAccess(**w) for w in winners])

    def set(self, rel_path: str, access: FileAccess) -> None:
        """Record a run-time rule (an upload). It goes to the overlay; shipped rules are never rewritten."""
        self.overlay[rel_path] = asdict(access)

    def drop(self, rel_path: str) -> None:
        """Forget a run-time rule (its upload was deleted)."""
        self.overlay.pop(rel_path, None)


def strictest(rules: list[FileAccess]) -> FileAccess:
    """Tied rules combined: readers every rule allows ("*" allows everyone), the highest data class, and the owner
    of the most restrictive rule (highest data class, then fewest readers)."""
    limited = [set(r.readers) for r in rules if "*" not in r.readers]
    readers: set[str] = set.intersection(*limited) if limited else {"*"}
    data_class = max((r.data_class for r in rules), key=DATA_CLASSES.index)
    strict = max(
        rules, key=lambda r: (DATA_CLASSES.index(r.data_class), -(len(r.readers) if "*" not in r.readers else 10**9))
    )
    return FileAccess(owner=strict.owner, readers=sorted(readers), data_class=data_class)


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


def parse_file(path: Path, file_id: str, version: str, limits: ParseLimits | None = None) -> ParsedFile:
    limits = limits or ParseLimits()
    ext = path.suffix.lower()
    pf = ParsedFile(file_id=file_id, path=str(path), version=version, kind=ext.lstrip("."))
    base = f"{file_id}@{version[:8]}"
    if ext in (".csv", ".tsv"):
        rows = list(csv.reader(io.StringIO(_text(path, pf)), delimiter="\t" if ext == ".tsv" else ","))
        if not any(cell.strip() for row in rows for cell in row):
            raise ValueError("the file is empty")
        pf.tables.append(_table("Sheet1", rows, base))
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl

        _check_archive(path, limits)
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        cells = 0
        for ws in wb.worksheets:
            sheet_rows: list[list] = []
            formats: list[list[bool]] = []
            for r in ws.iter_rows():
                cells += len(r)
                if cells > limits.max_cells:
                    wb.close()
                    raise FileTooLarge(f"the workbook has more than {limits.max_cells} cells")
                values = [_fmt(getattr(c, "value", None)) for c in r]
                if any(v is not None and v != "" for v in values):
                    sheet_rows.append(values)
                    formats.append([is_percent_format(getattr(c, "number_format", None)) for c in r])
            if sheet_rows:
                pf.tables.append(_table(ws.title, sheet_rows, base, formats))
        wb.close()
    elif ext in (".txt", ".md"):
        _paragraphs(pf, _text(path, pf), base, "p")
    elif ext == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data in (None, [], {}, ""):
            raise ValueError("the file is empty")
        if isinstance(data, list) and data and all(isinstance(r, dict) for r in data):
            cols = list(dict.fromkeys(k for r in data for k in r))
            pf.tables.append(_table("records", [cols] + [[r.get(c) for c in cols] for r in data], base))
        else:
            _paragraphs(pf, json.dumps(data, indent=1), base, "p")
    elif ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        if len(reader.pages) > limits.max_pages:
            raise FileTooLarge(f"the PDF has {len(reader.pages)} pages, more than {limits.max_pages}")
        blank = []
        for n, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            if not text.strip():
                blank.append(n)
            _paragraphs(pf, text, base, f"page{n}")
        if blank:
            pages = ", ".join(map(str, blank))
            pf.warnings.append(f"no text layer on page(s) {pages}: scanned pages are not read, so they hold no sources")
    else:
        raise ValueError(f"unsupported file type {ext}")
    if not pf.tables and not pf.paragraphs and not pf.warnings:
        raise ValueError("the file is empty")
    return pf


def _text(path: Path, pf: ParsedFile) -> str:
    """The text of a CSV, TSV, TXT or MD file: UTF-8, or UTF-16 with its byte-order mark, or Windows-1252.

    Bytes that are no text at all (another kind of file under this name) are refused, never read as gibberish.
    """
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252")
            if re.search(r"[\x00-\x08\x0e-\x19\x1b-\x1f]", text):  # a picture or a compressed file, not a sentence
                raise ValueError("the file is not text") from None
            pf.warnings.append("not saved as UTF-8: read as Windows-1252, so check names with accents or other scripts")
    if "\0" in text:
        raise ValueError("the file is not text")
    return text


def _check_archive(path: Path, limits: ParseLimits) -> None:
    """Refuse an XLSX whose members would unpack past the cap, before any of it is decompressed."""
    import zipfile

    with zipfile.ZipFile(path) as zf:
        total = sum(i.file_size for i in zf.infolist())
    if total > limits.max_unzipped_bytes:
        raise FileTooLarge(f"the workbook unpacks to {total} bytes, more than {limits.max_unzipped_bytes}")


def is_percent_format(number_format: object) -> bool:
    """True for an XLSX number format that shows the value times 100 with a % sign ("0%", "0.00%", "#,##0.0%").

    A % inside quotes ('0"%"') or escaped (0\\%) is a literal character that does not scale the value: not a percent
    format.
    """
    if not isinstance(number_format, str):
        return False
    bare = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", number_format)
    return "%" in bare


def _table(sheet: str, rows: list[list], base: str, formats: list[list[bool]] | None = None) -> Table:
    header = [str(c) if c is not None else _col_letter(i) for i, c in enumerate(rows[0])]
    out = []
    for r_i, row in enumerate(rows[1:], start=2):
        fmt_row = formats[r_i - 1] if formats is not None and r_i - 1 < len(formats) else []
        cells = []
        for c_i in range(len(header)):
            v = _num(_fmt(row[c_i] if c_i < len(row) else None))
            numeric = isinstance(v, (int, float)) and not isinstance(v, bool)
            # only an XLSX percent number format scales the stored value; a "%" in the column header labels the
            # column's unit (percent units: 12.5 is 12.5%), read from the header by exitchecks.unit_kind
            shown_pct = numeric and c_i < len(fmt_row) and fmt_row[c_i]
            cells.append(Cell(v, f"{base}:{sheet}!{_col_letter(c_i)}{r_i}", bool(shown_pct)))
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
    def __init__(
        self,
        root: Path,
        manifest: PermissionsManifest,
        extra_roots: dict[str, Path] | None = None,
        limits: ParseLimits | None = None,
    ):
        """`root` holds the shipped files; each extra root is catalogued under its prefix (e.g. "uploads")."""
        self.limits = limits or ParseLimits()
        # ingest (an upload) changes entries while answers read them on other threads
        self.lock = threading.RLock()
        self.root = Path(root)
        self.extra_roots = {k: Path(v) for k, v in (extra_roots or {}).items()}
        self.manifest = manifest
        self.entries: dict[str, CatalogueEntry] = {}
        self.parsed: dict[str, ParsedFile] = {}
        self.failures: dict[str, str] = {}
        self.unmatched: set[str] = set()  # files no permissions rule covers: admins only

    @staticmethod
    def file_id_for(rel: str) -> str:
        # an identifier, not a security control; kept as sha1 so file ids stay stable across releases
        return "f_" + hashlib.sha1(rel.encode(), usedforsecurity=False).hexdigest()[:10]

    def clear_incoming(self) -> None:
        """Remove what an upload cut off by a crash left half-written; it was never part of the catalogue."""
        for root in self.extra_roots.values():
            for p in root.rglob(f"{INCOMING}*"):
                p.unlink(missing_ok=True)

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
        with self.lock:
            return self._ingest(path)

    def _ingest(self, path: Path) -> CatalogueEntry | None:
        rel = self.rel_path(path)
        if path.suffix.lower() not in SUPPORTED:
            self.failures[rel] = f"unsupported file type {path.suffix or '(none)'}"
            return None
        access = self.manifest.access_for(rel)
        if access is None:
            # deny by default: no rule covers the file, so only admins may read it, at the strictest data class
            access = FileAccess(owner=ADMIN_PRINCIPAL, readers=[ADMIN_PRINCIPAL], data_class=DATA_CLASSES[-1])
            self.unmatched.add(rel)
        else:
            self.unmatched.discard(rel)
        version = hashlib.sha256(path.read_bytes()).hexdigest()
        fid = self.file_id_for(rel)
        if fid in self.entries and self.entries[fid].version == version:
            self._apply_access(fid, access)
            return self.entries[fid]
        try:
            pf = parse_file(path, fid, version, self.limits)
        except Exception as exc:  # noqa: BLE001 - any parser failure is listed for the admin, never silently skipped
            self.failures[rel] = f"parse failed: {exc}"
            return None
        return self._admit(rel, pf, access)

    def _admit(self, rel: str, pf: ParsedFile, access: FileAccess) -> CatalogueEntry:
        fid = pf.file_id
        self.failures.pop(rel, None)
        self.parsed[fid] = pf
        entry = CatalogueEntry(
            file_id=fid,
            path=rel,
            kind=pf.kind,
            version=pf.version,
            owner=access.owner,
            readers=list(access.readers),
            data_class=access.data_class,
            sheets=[{"sheet": t.sheet, "columns": t.columns, "rows": len(t.rows)} for t in pf.tables],
            date_range=_date_range(pf),
            summary=_summary(pf),
            warnings=list(pf.warnings),
        )
        self.entries[fid] = entry
        return entry

    @contextmanager
    def receive(self, rel: str, data: bytes) -> Iterator[tuple[ParsedFile, Path]]:
        """Read an upload for `rel` in full, beside the stored files and before anything there changes.

        Yields what was parsed and the hidden file holding the bytes, for `place` to put in position. A file that
        cannot be read raises UnreadableFile, with the stored file, its entry and its access rule as they were.
        """
        dest = self._upload_path(rel)
        if dest.suffix.lower() not in SUPPORTED:
            raise UnreadableFile(f"unsupported file type {dest.suffix or '(none)'}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        incoming = dest.with_name(f"{INCOMING}{uuid.uuid4().hex}{dest.suffix}")  # hidden: a scan never lists it
        try:
            with incoming.open("wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                pf = parse_file(incoming, self.file_id_for(rel), hashlib.sha256(data).hexdigest(), self.limits)
            except Exception as exc:  # any parser failure: the upload is refused, and the reason given
                raise UnreadableFile(f"parse failed: {exc}") from exc
            pf.path = str(dest)
            yield pf, incoming
        finally:
            incoming.unlink(missing_ok=True)

    def place(self, rel: str, pf: ParsedFile, incoming: Path, access: FileAccess | None) -> CatalogueEntry:
        """Put a received file in position, under `access`, or under the rule the file there has now when None.

        The file, its rule and its entry change together for every reader. LookupError when there is no `access` and
        the file has been deleted meanwhile.
        """
        with self.lock:
            if access is None and pf.file_id not in self.entries:
                raise LookupError("no such file")
            os.replace(incoming, self._upload_path(rel))
            if access is not None:
                self.manifest.set(rel, access)
            else:  # the access it is listed with, which a file whose rule was lost has too (admins only)
                now = self.entries[pf.file_id]
                access = FileAccess(now.owner, list(now.readers), now.data_class)
            return self._admit(rel, pf, access)

    def _upload_path(self, rel: str) -> Path:
        prefix, _, below = rel.partition("/")
        return self.extra_roots[prefix] / below

    def set_access(self, file_id: str, access: FileAccess) -> CatalogueEntry:
        """Change who may read an uploaded file, and its data class."""
        with self.lock:
            entry = self.entries[file_id]
            self.manifest.set(entry.path, access)
            self.unmatched.discard(entry.path)
            self._apply_access(file_id, access)
            return entry

    def remove(self, file_id: str) -> CatalogueEntry:
        """Delete an uploaded file: the file itself, its parsed copy, its entry and its access rule."""
        with self.lock:
            entry = self.entries[file_id]
            self._upload_path(entry.path).unlink(missing_ok=True)
            self.manifest.drop(entry.path)
            self.unmatched.discard(entry.path)
            self.parsed.pop(file_id, None)
            return self.entries.pop(file_id)

    def note_refused(self, rel: str, reason: str) -> None:
        """List a refused upload for the admin, unless a good file is stored under that name (it still serves)."""
        with self.lock:
            if self.file_id_for(rel) not in self.entries:
                self.failures[rel] = reason

    def is_upload(self, rel: str) -> bool:
        return rel.partition("/")[0] in self.extra_roots

    def _apply_access(self, fid: str, access: FileAccess) -> None:
        e = self.entries[fid]
        e.owner, e.readers, e.data_class = access.owner, list(access.readers), access.data_class

    def can_read(self, file_id: str, user_id: str, groups: set[str], admin: bool = False) -> bool:
        return self.readable(file_id, user_id, groups, admin) is not None

    def readable(self, file_id: str, user_id: str, groups: set[str], admin: bool = False) -> CatalogueEntry | None:
        """The file's entry when this user may read it now; None when they may not, or it has been deleted."""
        with self.lock:
            e = self.entries.get(file_id)
        if e is None:
            return None
        principals = {user_id, "*"} | {f"group:{g}" for g in groups}
        if admin:
            principals.add(ADMIN_PRINCIPAL)
        return e if e.owner == user_id or principals & set(e.readers) else None

    def permitted(self, user_id: str, groups: set[str], admin: bool = False) -> set[str]:
        with self.lock:
            return {fid for fid in self.entries if self.can_read(fid, user_id, groups, admin)}

    def entry(self, file_id: str) -> CatalogueEntry:
        with self.lock:
            return self.entries[file_id]

    def entries_for(self, file_ids: Iterable[str]) -> list[CatalogueEntry]:
        """The entries of these files, by path; a file deleted since the ids were listed is left out."""
        with self.lock:
            return sorted((self.entries[i] for i in file_ids if i in self.entries), key=lambda e: e.path)

    def snapshot(self) -> list[CatalogueEntry]:
        with self.lock:
            return list(self.entries.values())

    def failure_list(self) -> dict[str, str]:
        with self.lock:
            return dict(self.failures)

    def query(self, text: str, permitted: set[str], limit: int = 8) -> list[dict]:
        terms = [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1]
        scored = []
        with self.lock:
            chosen = [self.entries[fid] for fid in permitted if fid in self.entries]
        for e in chosen:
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
