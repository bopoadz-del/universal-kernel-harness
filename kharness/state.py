"""Saved state on disk: atomic writes, a schema version on every state file, migrations, and corrupt-file quarantine.

Every state file is a JSON envelope ``{"schema_version": N, "kind": "...", "items": ...}``.
Version 1 was the bare ``items`` value with no envelope; ``migrate`` upgrades it.
A file from a newer version is still loaded (unknown fields are ignored by the loaders), so a rollback to an
older release keeps working on state written by a newer one.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
log = logging.getLogger("kharness.state")


class StateError(Exception):
    """A state file that cannot be understood."""


def atomic_write_text(path: Path, text: str) -> None:
    """Write a file so that a crash leaves either the old or the new content, never a torn mix."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:  # make the rename itself durable
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def write_state(path: Path, kind: str, items: Any) -> None:
    doc = {"schema_version": SCHEMA_VERSION, "kind": kind, "items": items}
    atomic_write_text(path, json.dumps(doc, indent=1))


def _v1_to_v2(doc: Any, kind: str) -> dict:
    return {"schema_version": 2, "kind": kind, "items": doc}


MIGRATIONS: dict[int, Callable[[Any, str], dict]] = {1: _v1_to_v2}


def detect_version(doc: Any) -> int:
    if isinstance(doc, dict) and "schema_version" in doc:
        v = doc["schema_version"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise StateError(f"schema_version must be a positive integer, got {v!r}")
        return v
    return 1


def migrate(doc: Any, kind: str) -> dict:
    """Upgrade a parsed state document to the current schema version, step by step."""
    version = detect_version(doc)
    while version < SCHEMA_VERSION:
        doc = MIGRATIONS[version](doc, kind)
        version = detect_version(doc)
    if version > SCHEMA_VERSION:
        log.warning(
            "state file written by a newer schema; loading known fields only",
            extra={"kind": kind, "schema_version": version, "supported": SCHEMA_VERSION},
        )
    if not isinstance(doc, dict) or "items" not in doc:
        raise StateError(f"{kind} state has no items")
    if doc.get("kind", kind) != kind:
        raise StateError(f"expected {kind} state, found {doc.get('kind')!r}")
    return doc


def quarantine(path: Path, reason: str) -> Path:
    """Move a bad file aside (never delete it) and log loudly."""
    dest = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}")
    os.replace(path, dest)
    log.error(
        "state file unreadable; moved aside and falling back to the seed",
        extra={"file": str(path), "moved_to": str(dest), "reason": reason},
    )
    return dest


def read_state(path: Path, kind: str, parse: Callable[[Any], Any]) -> Any | None:
    """Return ``parse(items)``, or None when the file is missing or corrupt (a corrupt file is quarantined)."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        doc = migrate(json.loads(path.read_text(encoding="utf-8")), kind)
        return parse(doc["items"])
    except (ValueError, TypeError, KeyError, AttributeError, StateError) as exc:
        quarantine(path, f"{type(exc).__name__}: {exc}")
        return None
