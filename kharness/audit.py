"""Append-only audit log: one hash-chained JSON line per answer and per change."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last = self._tail_hash()

    def _tail_hash(self) -> str:
        if not self.path.exists():
            return "0" * 64
        last = "0" * 64
        with self.path.open() as fh:
            for line in fh:
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def append(self, kind: str, record: dict) -> dict:
        with self._lock:
            entry = {"ts": time.time(), "kind": kind, "record": record, "prev": self._last}
            entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True, default=str).encode()).hexdigest()
            with self.path.open("a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
            self._last = entry["hash"]
            return entry

    def verify(self) -> tuple[bool, int, str]:
        """Return (intact, entries, message). Any edit or deletion breaks the chain."""
        if not self.path.exists():
            return True, 0, "empty"
        prev = "0" * 64
        n = 0
        with self.path.open() as fh:
            for line in fh:
                if not line.strip():
                    continue
                n += 1
                e = json.loads(line)
                h = e.pop("hash")
                if e["prev"] != prev:
                    return False, n, f"entry {n} does not follow entry {n - 1}"
                if hashlib.sha256(json.dumps(e, sort_keys=True, default=str).encode()).hexdigest() != h:
                    return False, n, f"entry {n} was altered"
                prev = h
        return True, n, "intact"

    def tail(self, n: int = 50, user_id: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        lines = [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]
        if user_id:
            lines = [l for l in lines if l["record"].get("user") == user_id]
        return lines[-n:]
