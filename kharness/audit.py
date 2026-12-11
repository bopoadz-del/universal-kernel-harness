"""Append-only audit log: one hash-chained JSON line per answer and per change.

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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.recovery: dict[str, Any] | None = None
        self._last = self._recover_and_tail()
        if self.recovery:
            self.append("audit_recovered", dict(self.recovery))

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
        for line in data.split(b"\n"):
            e = _parse(line) if line.strip() else None
            if e is not None:
                last = e["hash"]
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
            return entry

    def verify(self) -> tuple[bool, int, str]:
        """Return (intact, entries, message). Any edit, insertion, deletion or reordering breaks the chain."""
        if not self.path.exists():
            return True, 0, "empty"
        prev = ZERO
        n = 0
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
        msg = "intact"
        if self.recovery:
            msg += f"; a torn final line was quarantined to {self.recovery['quarantined_to']} on start"
        return True, n, msg

    def tail(self, n: int = 50, user_id: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        entries = []
        for raw in self.path.read_bytes().split(b"\n"):
            e = _parse(raw) if raw.strip() else None
            if e is not None:
                entries.append(e)
        if user_id:
            entries = [e for e in entries if isinstance(e.get("record"), dict) and e["record"].get("user") == user_id]
        return entries[-n:]
