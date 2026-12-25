"""Checked calculators: a company's own Python functions, run as formulas in a child process.

The code comes from one place only: ``calculators/`` in the company's data folder, as it is on disk at the start, with
every file's sha256 in ``calculators.lock.json`` beside it. ``kharness lock-calculators`` writes that file; nothing the
server serves does. A file that is not listed, or differs from its hash, stops the start. Nothing here takes code from
a request or from a model: a formula only names a locked file, a function in it and one of the function's results.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import select
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import suppress
from pathlib import Path
from typing import Any

from .config import ConfigError
from .formulas import MAX_MAGNITUDE, Calculator, FormulaError

FOLDER = "calculators"  # in the data folder
LOCK_NAME = "calculators.lock.json"  # beside it
CALC_TIME_LIMIT = 5.0  # seconds one call may take, start of the child included
CALC_MEMORY_MB = 512  # address space of the child
MAX_ANSWER_BYTES = 256 * 1024  # what the child may write back
REMEMBERED = 4096  # results kept, by file content, function and inputs
CHILD = Path(__file__).with_name("calc_child.py")
log = logging.getLogger("kharness.calculators")


class CalculatorLockError(ConfigError):
    """The calculator files on disk are not the ones that were locked; the message names the file."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def files_on_disk(data_dir: Path) -> dict[str, str]:
    """Every file under the calculators folder, by its path from the data folder, with its sha256."""
    folder = Path(data_dir) / FOLDER
    if folder.is_symlink():
        raise CalculatorLockError(f"{folder} is a link; the calculators folder must be a real folder of the data")
    out: dict[str, str] = {}
    for p in sorted(folder.rglob("*")) if folder.is_dir() else []:
        name = p.relative_to(data_dir).as_posix()
        if p.is_symlink():
            raise CalculatorLockError(f"calculator file {name} is a link; only real files can be locked")
        if p.is_file():
            out[name] = _sha256(p.read_bytes())
    return out


def read_lock(data_dir: Path) -> dict[str, str]:
    """The locked files and their hashes; none where there is no lock file."""
    path = Path(data_dir) / LOCK_NAME
    if not path.exists():
        return {}
    try:
        files = json.loads(path.read_text(encoding="utf-8"))["files"]
        if not isinstance(files, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
            raise TypeError("files must be an object of {path: sha256}")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise CalculatorLockError(
            f"{path} cannot be read ({exc}); write it again with: kharness lock-calculators"
        ) from None
    return files


def write_lock(data_dir: Path) -> dict[str, str]:
    """Lock the calculator files as they are on disk now. Only `kharness lock-calculators` calls this."""
    files = files_on_disk(data_dir)
    path = Path(data_dir) / LOCK_NAME
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(json.dumps({"version": 1, "files": files}, indent=2) + "\n", encoding="utf-8")
    os.replace(fresh, path)
    return files


def verify(data_dir: Path) -> dict[str, str]:
    """The locked files, once every file on disk is the locked one. Anything else names the file and stops."""
    locked, found = read_lock(data_dir), files_on_disk(data_dir)
    again = "; check the file, then run: kharness lock-calculators --config <harness.json>"
    for name, digest in found.items():
        if name not in locked:
            raise CalculatorLockError(f"calculator file {name} is not listed in {LOCK_NAME}{again}")
        if locked[name] != digest:
            raise CalculatorLockError(f"calculator file {name} has changed since it was locked{again}")
    for name in locked:
        if name not in found:
            raise CalculatorLockError(f"calculator file {name} is listed in {LOCK_NAME} but is not on disk{again}")
    return locked


def _packages() -> list[str]:
    """Where the image's installed packages are, for the child to import from."""
    return [p for p in site.getsitepackages() if Path(p).is_dir()]


class Calculators:
    """The locked calculator files of one company, and the one way to run a function of theirs."""

    def __init__(self, data_dir: Path, time_limit: float = CALC_TIME_LIMIT, memory_mb: int = CALC_MEMORY_MB) -> None:
        self.data_dir = Path(data_dir)
        self.time_limit = time_limit
        self.memory_mb = memory_mb
        self.locked = verify(self.data_dir)
        self._results: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.confined: bool | None = None  # whether the kernel kept the last child to its own folder; None: none ran

    def check(self, calc: Calculator, qualified: str) -> None:
        """A formula may only name a file that was locked when this server started."""
        if calc.file not in self.locked:
            raise FormulaError(
                f"{qualified}: calculator file {calc.file!r} is not a locked file of this company's data folder; "
                f"put it under {FOLDER}/ on disk, run kharness lock-calculators, and restart"
            )

    def run(self, calc: Calculator, values: dict[str, float], qualified: str) -> float:
        """One result of the function for these inputs: a finite number within the allowed magnitude."""
        self.check(calc, qualified)
        where = f"{qualified}: calculator {calc.file}:{calc.function}"
        results = self._all_results(calc, values, where)
        if calc.result not in results:
            raise FormulaError(f"{where} returned no result named {calc.result!r} (it returns {sorted(results)})")
        value = results[calc.result]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise FormulaError(f"{where}: result {calc.result!r} is not a number")
        if math.isnan(value) or math.isinf(value):
            raise FormulaError(f"{where}: result {calc.result!r} is not a finite number")
        if abs(value) > MAX_MAGNITUDE:
            raise FormulaError(f"{where}: result {calc.result!r} exceeds the allowed magnitude {MAX_MAGNITUDE:g}")
        return float(value)

    def _all_results(self, calc: Calculator, values: dict[str, float], where: str) -> dict[str, Any]:
        """Everything the function returns for these inputs. A calculator is a function of its inputs alone, so the
        same file, function and inputs are run once and remembered: formulas that share a function share the run."""
        digest = self.locked[calc.file]
        key = (digest, calc.function, tuple(sorted(values.items())))
        with self._lock:
            if key in self._results:
                self._results.move_to_end(key)
                return self._results[key]
        results = self._child(calc, values, digest, where)
        with self._lock:
            self._results[key] = results
            while len(self._results) > REMEMBERED:
                self._results.popitem(last=False)
        return results

    def _child(self, calc: Calculator, values: dict[str, float], digest: str, where: str) -> dict[str, Any]:
        if sys.platform == "win32":
            raise FormulaError(f"{where}: checked calculators need the limits of a POSIX system; this is Windows")
        request = {
            "inputs": values,
            "sha256": digest,
            "root": str(self.data_dir / FOLDER),
            "packages": _packages(),
            "memory_bytes": self.memory_mb * 1024 * 1024,
            "cpu_seconds": math.ceil(self.time_limit) + 1,
        }
        command = [sys.executable, "-I", "-S", "-B", str(CHILD), str(self.data_dir / calc.file), calc.function]
        empty = tempfile.mkdtemp(prefix="kharness-calc-")
        try:
            raw = _exchange(command, json.dumps(request).encode(), empty, self.time_limit)
        except _Stopped as exc:
            raise FormulaError(f"{where} {exc}") from None
        finally:
            shutil.rmtree(empty, ignore_errors=True)
        try:
            answer = json.loads(raw.decode("utf-8"))
            if not isinstance(answer, dict):
                raise TypeError("not an object")
        except (ValueError, TypeError):
            raise FormulaError(f"{where} gave an answer that cannot be read") from None
        if "error" in answer:
            raise FormulaError(f"{where} failed: {answer['error']}")
        results = answer.get("results")
        if not isinstance(results, dict):
            raise FormulaError(f"{where} gave an answer that cannot be read")
        confined = answer.get("confined") is True
        if not confined and self.confined is not False:
            log.warning("this kernel cannot confine a calculator to its own folder; the other limits still apply")
        self.confined = confined
        return results

    def status(self) -> dict[str, Any]:
        """For the admin: which files are locked, and whether the kernel confines a calculator to its own folder."""
        return {"files": sorted(self.locked), "confined": self.confined}


class _Stopped(Exception):
    """The child gave no answer; the message says why, as the rest of a sentence."""


def _exchange(command: list[str], request: bytes, folder: str, seconds: float) -> bytes:
    """Run the child in its empty folder with no environment, and return what it wrote within the time limit."""
    deadline = time.monotonic() + seconds
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={},
        cwd=folder,
        start_new_session=True,  # its own process group: whatever it started ends with it
    )
    if proc.stdin is None or proc.stdout is None:  # both are pipes
        raise _Stopped("could not be started")
    try:
        with suppress(BrokenPipeError):  # a child that is already gone is reported below, by its exit
            proc.stdin.write(request)
            proc.stdin.close()
        chunks, size, fd = [], 0, proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise _Stopped(f"took longer than {seconds:g}s")
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_ANSWER_BYTES:
                raise _Stopped("wrote more than an answer")
            chunks.append(chunk)
        try:
            code = proc.wait(timeout=max(deadline - time.monotonic(), 0.5))
        except subprocess.TimeoutExpired:
            raise _Stopped(f"took longer than {seconds:g}s") from None
        if not chunks:
            raise _Stopped(f"stopped without a result ({_how(code)})")
        return b"".join(chunks)
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.kill()
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            with suppress(OSError):
                pipe.close()


def _how(code: int) -> str:
    if code >= 0:
        return f"exit code {code}"
    try:
        name = signal.Signals(-code).name
    except ValueError:
        name = str(-code)
    limits = {"SIGXCPU": "it used more processor time than allowed", "SIGKILL": "it was stopped by the system"}
    return limits.get(name, f"signal {name}")
