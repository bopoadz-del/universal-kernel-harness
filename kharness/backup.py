"""Back up and restore what a deployment wrote: its state directory, in one checked archive.

The archive is a gzipped tar: the files under ``state/``, then ``manifest.json`` (what it is, and the sha256 of every
file), so an archive cut short has none. The config and the data folder are the operator's own files and are not in it.

A backup may be taken while the server runs. A change of several files, such as an upload and its access rule, holds
the state directory's lock; the backup waits for it, links every file as that moment has them, lets go, and packs the
links. The audit log and the chats only grow, so their copies end at a full line; the log's anchor is taken before it,
so the copied log always reaches the copied anchor. Every file keeps its time, which is a chat's last use.

A restore writes only into an empty state directory and only once every file has been checked. An outward action that
was still open in the archive (kharness/egress.py) may have been carried out since, so a restore ends it as unknown: a
restored server sends and writes nothing that was asked for before.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO

from . import __version__
from .audit import AuditLog
from .catalogue import INCOMING
from .egress import ACTIONS, ActionStore
from .history import CHATS
from .state import LOCK, StateError, state_lock

FORMAT = 1
MANIFEST = "manifest.json"
PREFIX = "state/"
LOG = "audit.jsonl"
ANCHOR = LOG + ".anchor"
STAGE = ".restoring"
SNAPSHOT = ".backup-"
BLOCK = 1024 * 1024


class BackupError(StateError):
    """An archive that cannot be made, or one that must not be restored."""


def _paths(state_dir: Path) -> Iterator[str]:
    """Every file under the state directory, by its relative path; the anchor first and the audit log last."""
    names = []
    for path in state_dir.rglob("*"):
        name = path.relative_to(state_dir)
        if name.parts[0].startswith(SNAPSHOT) or name.as_posix() == LOCK:
            continue
        if path.is_symlink():
            raise BackupError(f"{path} is a link to somewhere else, which a backup would not hold")
        on_its_way = path.name.startswith(INCOMING) or (path.name.startswith(".") and path.name.endswith(".tmp"))
        if path.is_file() and not on_its_way:
            names.append(name.as_posix())
    order = {ANCHOR: 0, LOG: 2}
    yield from sorted(names, key=lambda n: (order.get(n, 1), n))


def _hold(state_dir: Path, snapshot: Path) -> dict[str, int]:
    """Link every state file below `snapshot`, as one moment had them. Returns how much of each file counts.

    A state file is replaced, never written over, so its link keeps that moment's content. Only the audit log and the
    chats grow in place: what is added later is beyond their counted size.
    """
    sizes: dict[str, int] = {}
    for name in _paths(state_dir):
        held = snapshot / name
        held.parent.mkdir(parents=True, exist_ok=True)
        try:
            try:
                os.link(state_dir / name, held)
            except OSError:  # a file system without hard links; a file that is gone fails here again
                shutil.copy2(state_dir / name, held)
        except FileNotFoundError:
            continue  # deleted meanwhile, as an ended chat's notes are
        sizes[name] = held.stat().st_size
    return sizes


def _full_lines(fh: BinaryIO, size: int) -> int:
    """How many of the first `size` bytes end at a full line; the file is left at its start."""
    end = size
    while end > 0:
        start = max(0, end - BLOCK)
        fh.seek(start)
        cut = fh.read(end - start).rfind(b"\n")
        if cut >= 0:
            end = start + cut + 1
            break
        end = start
    fh.seek(0)
    return end


class _Hashed:
    """A file being read, with the checksum of what was read so far."""

    def __init__(self, fh: IO[bytes]) -> None:
        self.fh = fh
        self.digest = hashlib.sha256()

    def read(self, n: int = -1) -> bytes:
        data = self.fh.read(n)
        self.digest.update(data)
        return data


def _grows(name: str) -> bool:
    return name == LOG or name.startswith(f"{CHATS}/")


def _add(tar: tarfile.TarFile, name: str, size: int, source: Any, at: float) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = size, 0o600, at
    tar.addfile(info, source)


def _pack(snapshot: Path, sizes: dict[str, int], tar: tarfile.TarFile) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    for name, size in sizes.items():
        with (snapshot / name).open("rb") as fh:
            source = _Hashed(fh)
            held = os.fstat(fh.fileno())
            _add(tar, PREFIX + name, _full_lines(fh, size) if _grows(name) else size, source, held.st_mtime)
        files[name] = {"sha256": source.digest.hexdigest()}
    return files


def write_backup(state_dir: Path, archive: Path, enterprise_name: str, server_stopped: bool = False) -> dict[str, Any]:
    """Archive the state directory. The archive appears only when it is whole; an existing file is never replaced.

    `server_stopped` is the caller's word that nothing writes to the state, for a system without file locks.
    """
    state_dir, archive = Path(state_dir).resolve(), Path(archive).resolve()
    if not state_dir.is_dir():
        raise BackupError(f"there is no state directory {state_dir}; nothing to back up")
    if (state_dir / STAGE).exists():
        raise BackupError(f"a restore into {state_dir} was cut short; there is no whole state to back up")
    if state_dir in archive.parents:
        raise BackupError(f"{archive} lies inside the state directory it would back up; write it elsewhere")
    archive.parent.mkdir(parents=True, exist_ok=True)
    part = archive.with_name(f".{archive.name}.{os.getpid()}.part")
    about = {"format": FORMAT, "enterprise_name": enterprise_name, "kharness": __version__, "created": time.time()}
    snapshot = Path(tempfile.mkdtemp(prefix=SNAPSHOT, dir=state_dir))
    try:
        with state_lock(state_dir, alone=True) as held:
            if not held and not server_stopped:
                raise BackupError(
                    "this system has no file locks, so a running server cannot be made to wait; stop it and give "
                    "--server-stopped"
                )
            sizes = _hold(state_dir, snapshot)
        fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # it holds the company's files
        with os.fdopen(fd, "wb") as out:
            with tarfile.open(fileobj=out, mode="w:gz") as tar:
                manifest = about | {"files": _pack(snapshot, sizes, tar)}
                data = json.dumps(manifest, indent=1).encode()
                _add(tar, MANIFEST, len(data), io.BytesIO(data), time.time())
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(part, archive)  # unlike a rename, this fails when the archive is already there
        except FileExistsError:
            raise BackupError(f"{archive} already exists; give the backup a new name") from None
    finally:
        shutil.rmtree(snapshot)
        part.unlink(missing_ok=True)
    return manifest


def _unpack(tar: tarfile.TarFile, stage: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """Write the archive's files below `stage`. Returns their checksums and the manifest that must match them."""
    found: dict[str, str] = {}
    while (member := tar.next()) is not None:
        fh = tar.extractfile(member) if member.isfile() else None
        if fh is None:
            raise BackupError(f"{member.name!r} in it is no plain file")
        if member.name == MANIFEST:
            if tar.next() is not None:
                raise BackupError("something follows its manifest")
            return found, json.loads(fh.read())
        name = member.name.removeprefix(PREFIX)
        path = PurePosixPath(name)
        outside = name == member.name or not path.parts or path.is_absolute() or ".." in path.parts
        if outside or path.parts[0] == STAGE:
            raise BackupError(f"it names a file that is none of a state directory's: {member.name!r}")
        dest = stage / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = _Hashed(fh)
        with dest.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            while chunk := source.read(BLOCK):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        os.utime(dest, (member.mtime, member.mtime))
        found[name] = source.digest.hexdigest()
    raise BackupError("it has no manifest, so it is no kharness backup or it was cut short")


def _check(found: dict[str, str], manifest: dict[str, Any], enterprise_name: str) -> None:
    if manifest["format"] != FORMAT:
        raise BackupError(f"its format is {manifest['format']!r}; this release reads format {FORMAT}")
    if manifest["enterprise_name"] != enterprise_name:
        raise BackupError(
            f"it was made for {manifest['enterprise_name']!r} and this config is {enterprise_name!r}; restore it "
            "under its own name, then rename"
        )
    if isinstance(manifest["created"], bool) or not isinstance(manifest["created"], (int, float)):
        raise BackupError(f"its manifest gives {manifest['created']!r} as the time it was made")
    listed = {name: about["sha256"] for name, about in manifest["files"].items()}
    wrong = sorted(n for n in {*listed, *found} if listed.get(n) != found.get(n))
    if wrong:
        raise BackupError(f"{len(wrong)} of its files are missing, damaged or not in its manifest, first {wrong[0]!r}")


def restore_backup(archive: Path, state_dir: Path, enterprise_name: str) -> dict[str, Any]:
    """Fill an empty (or absent) state directory from an archive, or leave it as it was. Returns the manifest."""
    archive, state_dir = Path(archive), Path(state_dir)
    if state_dir.exists() and {p.name for p in state_dir.iterdir()} - {LOCK}:
        raise BackupError(
            f"the state directory {state_dir} is not empty; stop the server and move it aside, then restore again"
        )
    existed = state_dir.exists()
    stage = state_dir / STAGE
    stage.mkdir(parents=True)
    try:
        with archive.open("rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        with gzip.open(archive) as packed:
            with tarfile.open(fileobj=packed, mode="r:") as tar:
                found, manifest = _unpack(tar, stage)
            while packed.read(BLOCK):  # its own checksum stands at the very end
                pass
        _check(found, manifest, enterprise_name)
        ok, _, message = AuditLog.open_readonly(stage / LOG).verify()
        actions = ActionStore(stage / ACTIONS, 0.0).end_open(
            "the state was restored from a backup, and it may have been carried out since", time.time()
        )
        entry = {
            "actions_ended": actions,
            "archive_sha256": digest,
            "created": manifest["created"],
            "audit_intact": ok,
            "audit_message": message,
        }
        AuditLog(stage / LOG).append("state_restored", entry)
    except BaseException as exc:  # whatever is wrong with an archive, the state directory is left as it was
        shutil.rmtree(stage)
        if not existed:
            state_dir.rmdir()
        if not isinstance(exc, Exception):
            raise
        raise BackupError(f"{archive} was not restored: {type(exc).__name__}: {exc}") from exc
    for path in stage.iterdir():
        os.replace(path, state_dir / path.name)
    stage.rmdir()
    return manifest | {"audit_intact": ok, "audit_message": message, "actions_ended": actions}
