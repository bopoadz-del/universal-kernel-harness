"""Append-only audit log: one hash-chained JSON line per answer and per change, with an anchored tail.

The chain: every entry carries the hash of the one before it, so editing, inserting, reordering or deleting an entry
in the middle of the log breaks the chain at that point.

The anchor: the chain alone cannot show that the newest entries were cut off (a truncated log is still a valid
chain). So every append also rewrites, atomically, a separate anchor file (``audit.jsonl.anchor``) holding the
entry count and the hash of the newest entry. ``verify()`` fails when the log does not reach the anchored head:
deleting or truncating the newest entries is detected. Out of scope: an attacker who can rewrite both the log and
the anchor consistently (or forge new entries, since the chain uses no secret key) is not detected; keep a copy of
the anchor, or ship the log, somewhere that attacker cannot write.

Crash recovery: a crash while appending can leave a torn (partial) final line. On open, a torn final line is moved
to a quarantine file next to the log and an ``audit_recovered`` entry recording its size and hash is appended to the
chain, so the recovery is itself audited and never silent. Any damage before the final line is left in place and
reported by ``verify()``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .state import atomic_write_text

ZERO = "0" * 64
log = logging.getLogger("kharness.audit")


def _entry_hash(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()


def _parse(line: bytes) -> dict | None:
    try:
        e = json.loads(line)
    except ValueError:
        return None
    if not isinstance(e, dict) or not isinstance(e.get("hash"), str) or "prev" not in e:
        return None
    return e


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.anchor_path = self.path.with_name(self.path.name + ".anchor")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.recovery: dict[str, Any] | None = None
        # set when the log on disk does not reach the anchored head (truncated or rewritten while stopped): the anchor
        # is then frozen, never rewritten, so verify() keeps failing until an operator restores or re-anchors the log
        self.tail_error: str | None = None
        self.anchor_created: dict[str, Any] | None = None  # set when a missing anchor was (re)created on open
        self._count = 0
        self._last = self._recover_and_tail()
        self._check_anchor_on_open()
        if self.recovery:
            self.append("audit_recovered", dict(self.recovery))

    @classmethod
    def open_readonly(cls, path: Path) -> AuditLog:
        """A handle for verify() and tail() that writes nothing: no recovery, no anchor update."""
        self = cls.__new__(cls)
        self.path = Path(path)
        self.anchor_path = self.path.with_name(self.path.name + ".anchor")
        self._lock = threading.Lock()
        self.recovery = None
        self.tail_error = None
        self.anchor_created = None
        self._count = 0
        self._last = ZERO
        return self

    # ---------- the anchor ----------
    def read_anchor(self) -> dict[str, Any] | None:
        """The anchor ({"entries": n, "head": hash}), or None when there is none."""
        try:
            data = json.loads(self.anchor_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError:
            return {"entries": -1, "head": "", "unreadable": True}
        entries, head = (data.get("entries"), data.get("head")) if isinstance(data, dict) else (None, None)
        if isinstance(entries, bool) or not isinstance(entries, int) or not isinstance(head, str):
            return {"entries": -1, "head": "", "unreadable": True}
        return {"entries": entries, "head": head}

    def _write_anchor(self) -> None:
        if self.tail_error is None:
            atomic_write_text(self.anchor_path, json.dumps({"entries": self._count, "head": self._last}))

    def _chain_hashes(self) -> list[str]:
        out = []
        if self.path.exists():
            for raw in self.path.read_bytes().split(b"\n"):
                e = _parse(raw) if raw.strip() else None
                if e is not None:
                    out.append(e["hash"])
        return out

    def _check_anchor_on_open(self) -> None:
        anchor = self.read_anchor()
        if anchor is None:
            if self._count:
                # a log written before anchoring existed, or an anchor someone deleted: anchor it now, audibly
                self.anchor_created = {"entries": self._count, "head": self._last}
                self._write_anchor()
                self.append("audit_anchor_created", {"entries": self._count, "head": self._last})
            return
        problem = _anchor_problem(anchor, self._chain_hashes())
        if problem:
            self.tail_error = problem
            log.error("audit log does not reach its anchored head; the anchor is frozen", extra={"problem": problem})
        elif anchor["entries"] != self._count:
            self._write_anchor()  # the log is ahead (a crash between the line and the anchor write): catch up

    def _recover_and_tail(self) -> str:
        if not self.path.exists():
            return ZERO
        data = self.path.read_bytes()
        if not data.strip():
            return ZERO
        ended = data.endswith(b"\n")
        lines = data.split(b"\n")
        if ended:
            lines = lines[:-1]
        idx = len(lines) - 1  # the final non-blank line
        while idx >= 0 and not lines[idx].strip():
            idx -= 1
        if _parse(lines[idx]) is None:
            torn = b"\n".join(lines[idx:]) + (b"\n" if ended else b"")
            kept = b"".join(line + b"\n" for line in lines[:idx])
            qpath = self.path.with_name(f"{self.path.name}.torn-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}")
            qpath.write_bytes(torn)
            atomic_write_text(self.path, kept.decode("utf-8", errors="surrogateescape"))
            self.recovery = {
                "torn_bytes": len(torn),
                "torn_sha256": hashlib.sha256(torn).hexdigest(),
                "quarantined_to": qpath.name,
                "line": idx + 1,
            }
            log.error(
                "audit log had a torn final line; quarantined it and recorded the recovery",
                extra={"recovery": self.recovery},
            )
            data = kept
        elif not ended:
            with self.path.open("ab") as fh:  # complete the last line so the next append starts cleanly
                fh.write(b"\n")
        last = ZERO
        count = 0
        for line in data.split(b"\n"):
            e = _parse(line) if line.strip() else None
            if e is not None:
                last = e["hash"]
                count += 1
        self._count = count
        return last

    def append(self, kind: str, record: dict) -> dict:
        with self._lock:
            entry: dict[str, Any] = {"ts": time.time(), "kind": kind, "record": record, "prev": self._last}
            entry["hash"] = _entry_hash(entry)
            with self.path.open("a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            self._last = entry["hash"]
            self._count += 1
            self._write_anchor()
            return entry

    def verify(self) -> tuple[bool, int, str]:
        """Return (intact, entries, message).

        Fails when an entry was edited, inserted, removed or reordered (the chain breaks), and when the log does not
        reach the anchored head (the newest entries were deleted or the log was truncated).
        """
        anchor = self.read_anchor()
        if not self.path.exists():
            if anchor and anchor["entries"] != 0:
                return False, 0, f"the log is missing but the anchor records {anchor['entries']} entries"
            return True, 0, "empty"
        prev = ZERO
        n = 0
        hashes: list[str] = []
        with self.path.open("rb") as fh:
            for line in fh:
                if not line.strip():
                    continue
                n += 1
                e = _parse(line)
                if e is None:
                    return False, n, f"entry {n} is not a valid audit record"
                h = e.pop("hash")
                if e["prev"] != prev:
                    return False, n, f"entry {n} does not follow entry {n - 1}"
                if _entry_hash(e) != h:
                    return False, n, f"entry {n} was altered"
                prev = h
                hashes.append(h)
        if anchor is None:
            if n:
                return False, n, "the anchor file is missing, so truncation of the newest entries cannot be ruled out"
        else:
            problem = _anchor_problem(anchor, hashes)
            if problem:
                return False, n, problem
        msg = "intact"
        if self.recovery:
            msg += f"; a torn final line was quarantined to {self.recovery['quarantined_to']} on start"
        return True, n, msg

    def status(self) -> dict[str, Any]:
        return {"anchor": self.read_anchor(), "tail_error": self.tail_error, "anchor_created": self.anchor_created}

    def tail(self, n: int = 50, user_id: str | None = None) -> list[dict]:
        """The newest n entries (for one user, when given), oldest first.

        Reads the file backwards in blocks and stops once n matching entries are found, so the cost follows n and
        the size of those entries, not the size of the whole log.
        """
        if n <= 0 or not self.path.exists():
            return []
        found: list[dict] = []
        for raw in _lines_from_end(self.path):
            e = _parse(raw) if raw.strip() else None
            if e is None:
                continue
            if user_id and not (isinstance(e.get("record"), dict) and e["record"].get("user") == user_id):
                continue
            found.append(e)
            if len(found) == n:
                break
        return found[::-1]


TAIL_BLOCK = 64 * 1024


def _lines_from_end(path: Path) -> Iterator[bytes]:
    """The file's lines, newest first, read in blocks from the end."""
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        rest = b""
        while pos > 0:
            step = min(TAIL_BLOCK, pos)
            pos -= step
            fh.seek(pos)
            chunk = fh.read(step) + rest
            lines = chunk.split(b"\n")
            rest = lines[0]
            yield from reversed(lines[1:])
        if rest:
            yield rest


def _anchor_problem(anchor: dict[str, Any], hashes: list[str]) -> str | None:
    """Why the chain (its entry hashes, oldest first) does not reach the anchored head, or None when it does."""
    if anchor.get("unreadable"):
        return "the anchor file is unreadable"
    want, head = anchor["entries"], anchor["head"]
    if want < 0:
        return "the anchor records a negative entry count"
    if want == 0:
        return None if head == ZERO else "the anchor records 0 entries but a non-empty head"
    if len(hashes) < want:
        return (
            f"the log ends at entry {len(hashes)} but the anchor records {want} entries: "
            "the newest entries were deleted or the log was truncated"
        )
    if hashes[want - 1] != head:
        return f"entry {want} does not match the anchored head: the log was rewritten from there"
    return None
