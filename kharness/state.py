"""Saved state on disk: atomic writes, a schema version on every state file, migrations, and corrupt-file quarantine.

Every state file is a JSON envelope ``{"schema_version": N, "kind": "...", "items": ...}``.
Version 1 (release 0.1.0, commit c8bb64c, which wrote no ``schema_version`` at all) was the bare ``items`` value with
no envelope. Version 2 was introduced by commit 083b5c7 (never released; there is no 0.2 release) and is what 0.3.0
reads and writes. ``migrate`` upgrades a version-1 file in memory and
``read_state`` first copies the version-1 file to ``<name>.v1.bak``, so the upgrade can be undone.

Going back: release 0.1.0 cannot read a version-2 file. ``downgrade_state_dir`` (``kharness migrate-state --down``)
rewrites every state file as version 1 (bare items, only the fields version 1 knew), or restores the ``.v1.bak``
copies, keeping the version-2 files as ``<name>.v2.bak``. A file from a newer schema than this release knows is
still loaded (unknown fields are ignored, with a warning).
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if sys.platform != "win32":
    import fcntl

SCHEMA_VERSION = 2
LOCK = ".lock"
log = logging.getLogger("kharness.state")


class StateError(Exception):
    """A state file that cannot be understood."""


class CorruptStateError(StateError):
    """A saved state file is unreadable and the operator has not allowed starting over from the seed."""


@contextmanager
def state_lock(state_dir: Path, alone: bool = False, seconds: float = 60.0) -> Iterator[bool]:
    """Hold the state directory while a change of several files is made, or, with `alone`, while none is being made.

    Changes share the lock, so they never wait for each other; `alone` waits until none is under way, also in
    another process, and raises StateError after `seconds`. Yields False, holding nothing, where the system or the
    file system has no such locks.
    """
    if sys.platform == "win32":
        yield False
        return
    with (Path(state_dir) / LOCK).open("a+") as fh:  # NFS shares a lock only on a file open for reading as well
        end = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(fh, (fcntl.LOCK_EX if alone else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise StateError(f"{state_dir} was in use for {seconds:g} seconds; try again") from None
                time.sleep(0.01)
            except OSError as exc:
                if exc.errno not in (errno.ENOLCK, errno.ENOTSUP, errno.EINVAL):
                    raise
                yield False
                return
        yield True  # closing the file lets go


def _temporary(path: Path, data: bytes) -> Path:
    """A finished copy of a file's next content beside it, on disk before anything is replaced."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


def atomic_write_all(files: list[tuple[Path, str]]) -> None:
    """Write several files so that a failure (a full disk) leaves every one of them as it was, and a crash leaves each
    with either its old or its new content, never a torn mix.

    Everything that needs room is written first, the old contents too; only then are the files renamed into place.
    """
    new: list[tuple[Path, Path]] = []
    old: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        for path, text in files:
            new.append((path, _temporary(path, text.encode("utf-8"))))
        if len(files) > 1:
            old = {path: _temporary(path, path.read_bytes()) for path, _ in files if path.exists()}
        for path, tmp in new:
            os.replace(tmp, path)
            replaced.append(path)
    except BaseException:
        for path in replaced:
            if path in old:
                os.replace(old[path], path)
            else:
                path.unlink(missing_ok=True)
        raise
    finally:
        for tmp in [*(t for _, t in new), *old.values()]:
            tmp.unlink(missing_ok=True)
    for folder in {path.parent for path, _ in files}:
        try:  # make the renames themselves durable
            dfd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass


def atomic_write_text(path: Path, text: str) -> None:
    """Write a file so that a crash leaves either the old or the new content, never a torn mix."""
    atomic_write_all([(Path(path), text)])


def write_states(states: list[tuple[Path, str, Any]]) -> None:
    """Save several state files together: all of them, or on an error none (see `atomic_write_all`)."""
    docs = [(path, {"schema_version": SCHEMA_VERSION, "kind": kind, "items": items}) for path, kind, items in states]
    atomic_write_all([(path, json.dumps(doc, indent=1)) for path, doc in docs])


def write_state(path: Path, kind: str, items: Any) -> None:
    write_states([(path, kind, items)])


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
        "state file unreadable; moved aside and falling back to the seed (allow_state_reset is set)",
        extra={"file": str(path), "moved_to": str(dest), "reason": reason},
    )
    return dest


def backup_path(path: Path, version: int) -> Path:
    return Path(path).with_name(f"{Path(path).name}.v{version}.bak")


def read_state(
    path: Path,
    kind: str,
    parse: Callable[[Any], Any],
    on_reset: Callable[[Path, Path, str], None] | None = None,
) -> Any | None:
    """Return ``parse(items)``, or None when the file is missing.

    A corrupt file stops the caller: CorruptStateError, with the file left where it is, because falling back to the
    seed would silently drop every saved formula, kernel or permission change. Only when the operator allows a reset
    (``on_reset`` is given) is the file moved aside and None returned; ``on_reset(path, moved_to, reason)`` then
    records the reset (the harness writes an audit entry).

    A file of an older schema version is copied to ``<name>.v<N>.bak`` before it is migrated.
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        version = detect_version(raw)
        doc = migrate(raw, kind)
        items = parse(doc["items"])
        if version < SCHEMA_VERSION:
            shutil.copy2(path, backup_path(path, version))
            log.warning(
                "migrated a state file; the original is kept",
                extra={
                    "file": str(path),
                    "from": version,
                    "to": SCHEMA_VERSION,
                    "backup": backup_path(path, version).name,
                },
            )
        return items
    except (ValueError, TypeError, KeyError, AttributeError, StateError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
        if on_reset is None:
            raise CorruptStateError(
                f"state file {path} is unreadable ({reason}). Restore it from a backup, or set "
                '"allow_state_reset": true in the config to move it aside and start again from the seed'
            ) from exc
        moved = quarantine(path, reason)
        on_reset(path, moved, reason)
        return None


def read_or_set_aside(path: Path, kind: str, parse: Callable[[Any], Any]) -> Any | None:
    """One record of many, each in a file of its own: None when it is gone, or when it cannot be read. That one is moved
    aside under another ending, so it is never used and never stops the others."""
    try:
        return read_state(path, kind, parse)
    except FileNotFoundError:  # gone since it was looked for
        return None
    except CorruptStateError as exc:
        os.replace(path, Path(path).with_suffix(".corrupt"))
        log.error("not a saved record; moved aside", extra={"kind": kind, "file": path.name, "reason": str(exc)})
        return None


# ---------------------------------------------------------------- going back to schema version 1
STATE_FILES = {"formulas.json": "formulas", "kernels.json": "kernels", "permissions.json": "permissions"}
# the record fields schema version 1 (kharness 0.1.0) knew; release 0.1.0 fails on any other field
V1_FORMULA: tuple[str, ...] = ("name", "namespace", "quantity", "unit", "inputs", "expression", "tests", "author")
V1_FORMULA += ("version", "status", "review_note")
V1_FORMULA_INPUT = ("name", "unit", "min", "max")
V1_FORMULA_TEST = ("inputs", "expected", "tolerance")
V1_KERNEL: tuple[str, ...] = ("name", "purpose", "when_to_use", "steps", "examples", "layer", "author", "owner")
V1_KERNEL += ("version", "approval_hash", "status", "flag_note", "uses", "last_used", "created")
V1_KERNEL_EXAMPLE = ("formula", "inputs", "expected", "tolerance")
V1_ACCESS = ("owner", "readers", "data_class")


def _keep(d: Any, keys: tuple[str, ...], what: str) -> dict:
    if not isinstance(d, dict):
        raise StateError(f"{what} must be an object")
    return {k: d[k] for k in keys if k in d}


def to_v1(kind: str, items: Any) -> Any:
    """The version-1 form of a state file's items: the bare value, with only the fields version 1 knew."""
    if kind == "formulas":
        if not isinstance(items, list):
            raise StateError("formulas must be a list")
        out = []
        for f in items:
            if isinstance(f, dict) and f.get("calculator") is not None:
                name = f"{f.get('namespace')}.{f.get('name')}"
                raise StateError(f"formula {name} runs a calculator, which version 1 cannot hold: withdraw it first")
            r = _keep(f, V1_FORMULA, "formula")
            r["inputs"] = [_keep(i, V1_FORMULA_INPUT, "formula input") for i in r.get("inputs", [])]
            r["tests"] = [_keep(t, V1_FORMULA_TEST, "formula test") for t in r.get("tests", [])]
            out.append(r)
        return out
    if kind == "kernels":
        if not isinstance(items, list):
            raise StateError("kernels must be a list")
        out = []
        for k in items:
            r = _keep(k, V1_KERNEL, "kernel")
            r["examples"] = [_keep(e, V1_KERNEL_EXAMPLE, "kernel example") for e in r.get("examples", [])]
            out.append(r)
        return out
    if kind == "permissions":
        if not isinstance(items, dict):
            raise StateError("permissions must be an object")
        return {path: _keep(rule, V1_ACCESS, f"permission rule {path}") for path, rule in items.items()}
    raise StateError(f"unknown state kind {kind!r}")


def downgrade_state_dir(state_dir: Path, from_backup: bool = False) -> list[str]:
    """Rewrite every state file in `state_dir` as schema version 1. Returns one line per file, saying what was done.

    Each current file is first kept as ``<name>.v2.bak``. With `from_backup`, the ``.v1.bak`` copy written when the
    file was migrated is restored instead (changes made since the upgrade are then lost; they stay in the .v2.bak).
    """
    state_dir = Path(state_dir)
    done = []
    for name, kind in STATE_FILES.items():
        path = state_dir / name
        if not path.exists():
            done.append(f"{name}: absent, nothing to do")
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StateError(f"{path} is not valid JSON: {exc}") from None
        version = detect_version(doc)
        if version == 1 and not from_backup:
            done.append(f"{name}: already version 1")
            continue
        if from_backup:
            bak = backup_path(path, 1)
            if not bak.exists():
                raise StateError(f"{bak} does not exist: no version-1 copy to restore; run without --from-backup")
            text = bak.read_text(encoding="utf-8")
            to_v1(kind, json.loads(text))  # check the copy is a version-1 file before restoring it
            how = f"restored from {bak.name}"
        else:
            if version > SCHEMA_VERSION:
                raise StateError(f"{path} is schema version {version}; this release only knows up to {SCHEMA_VERSION}")
            text = json.dumps(to_v1(kind, migrate(doc, kind)["items"]), indent=1)
            how = f"rewritten as version 1 from version {version}"
        if version != 1:
            shutil.copy2(path, backup_path(path, version))
            how += f" (version {version} kept as {backup_path(path, version).name})"
        atomic_write_text(path, text)
        done.append(f"{name}: {how}")
    return done


def upgrade_state_dir(state_dir: Path) -> list[str]:
    """Rewrite every state file in `state_dir` at the current schema version (older files are backed up first)."""
    state_dir = Path(state_dir)
    done = []
    for name, kind in STATE_FILES.items():
        path = state_dir / name
        if not path.exists():
            done.append(f"{name}: absent, nothing to do")
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StateError(f"{path} is not valid JSON: {exc}") from None
        version = detect_version(doc)
        if version >= SCHEMA_VERSION:
            done.append(f"{name}: already version {version}")
            continue
        shutil.copy2(path, backup_path(path, version))
        write_state(path, kind, migrate(doc, kind)["items"])
        done.append(f"{name}: upgraded from version {version} (original kept as {backup_path(path, version).name})")
    return done
