"""The child process a checked calculator runs in. Started by kharness/calculators.py, never imported by the server.

    python -I -S -B calc_child.py <calculator file> <function>      (the request is one JSON object on stdin)

It uses the standard library only, so it starts without the server's packages and without their start-up hooks. Before
the company's file is read it gives up what it does not need: its output and error streams, the right to write files,
memory and processor time above the limits, and, where the kernel can, every folder but its own empty one and the
network. Then it loads the file, calls the function with the inputs it was given, and writes one JSON object:
``{"results": {name: number or null}, "confined": bool}`` or ``{"error": reason}``.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
import types
from typing import Any

MAX_REASON = 300  # characters of an error's reason that go back to the server
MAX_RESULTS = 256  # results one function may return

# Landlock (Linux): the system calls and the rights this process gives up. Numbers are the kernel's own.
_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_VERSION_FLAG, _RULE_PATH_BENEATH, _NO_NEW_PRIVS = 1, 1, 38
_WRITE_FILE, _REMOVE_DIR, _REMOVE_FILE = 1 << 1, 1 << 4, 1 << 5
_MAKE = (1 << 6) | (1 << 7) | (1 << 8) | (1 << 9) | (1 << 10) | (1 << 11) | (1 << 12)  # every kind of new entry
_REFER, _TRUNCATE = 1 << 13, 1 << 14  # known from the 2nd and 3rd version on
_TCP = (1 << 0) | (1 << 1)  # bind and connect, from the 4th version on
_SCOPED = (1 << 0) | (1 << 1)  # other processes' abstract sockets and signals, from the 6th version on


class _Ruleset(ctypes.Structure):
    _fields_ = (("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scoped", ctypes.c_uint64))


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = (("allowed", ctypes.c_uint64), ("parent", ctypes.c_int32))


def confine(folder: str) -> bool:
    """Leave this process nothing to write but `folder`, and no TCP connection. False where the kernel cannot."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        syscall = ctypes.CDLL(None, use_errno=True).syscall
        version = syscall(_CREATE_RULESET, None, 0, _VERSION_FLAG)
        if version < 1:
            return False
        fs = _WRITE_FILE | _REMOVE_DIR | _REMOVE_FILE | _MAKE
        fs |= (_REFER if version >= 2 else 0) | (_TRUNCATE if version >= 3 else 0)
        rules = _Ruleset(fs, _TCP if version >= 4 else 0, _SCOPED if version >= 6 else 0)
        size = 24 if version >= 6 else 16 if version >= 4 else 8
        ruleset = syscall(_CREATE_RULESET, ctypes.byref(rules), size, 0)
        if ruleset < 0:
            return False
        parent = os.open(folder, os.O_PATH | os.O_DIRECTORY)
        own = _PathBeneath(fs, parent)
        if syscall(_ADD_RULE, ruleset, _RULE_PATH_BENEATH, ctypes.byref(own), 0) != 0:
            return False
        if ctypes.CDLL(None).prctl(_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            return False
        return bool(syscall(_RESTRICT_SELF, ruleset, 0) == 0)
    except (OSError, AttributeError, ValueError):
        return False


def limit(memory_bytes: int, cpu_seconds: int) -> None:
    """Memory and processor time up to the limits, no core file, and no file with anything in it."""
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))


def number(value: Any) -> float | None:
    """A result as a number; None for anything else, and the server says which result that was."""
    if isinstance(value, bool) or not hasattr(type(value), "__float__"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def run(path: str, function: str, request: dict[str, Any]) -> dict[str, Any]:
    sys.dont_write_bytecode = True
    sys.path[:0] = [request["root"]]  # a calculator may be several files of the locked folder
    sys.path += request["packages"]  # the packages the image installs; their start-up hooks are never run
    with open(path, "rb") as fh:
        source = fh.read()
    if hashlib.sha256(source).hexdigest() != request["sha256"]:
        raise ImportError("the file is not the one that was locked; restart the server after locking it again")
    module = types.ModuleType("checked_calculator")
    module.__file__ = path
    exec(compile(source, path, "exec"), module.__dict__)  # noqa: S102 - the company's own file, checked by its hash
    target = getattr(module, function, None)
    if not callable(target):
        raise AttributeError(f"the file has no function {function!r}")
    results = target(**request["inputs"])
    if not isinstance(results, dict) or not all(isinstance(k, str) for k in results):
        raise TypeError("the function must return an object of {result name: number}")
    if len(results) > MAX_RESULTS:
        raise ValueError(f"the function returns more than {MAX_RESULTS} results")
    return {name: number(value) for name, value in results.items()}


def main() -> None:
    path, function = sys.argv[1], sys.argv[2]
    request = json.loads(sys.stdin.read())
    os.environ.clear()  # the interpreter may set a locale variable of its own: the company's code sees none
    answer = os.dup(1)  # the one way back; whatever the company's code prints goes nowhere
    nowhere = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):
        os.dup2(nowhere, stream)
    out: dict[str, Any]
    try:
        limit(int(request["memory_bytes"]), int(request["cpu_seconds"]))
        confined = confine(os.getcwd())
        out = {"results": run(path, function, request), "confined": confined}
    except MemoryError:
        out = {"error": "it needed more memory than the limit allows"}
    except BaseException as exc:  # noqa: BLE001 - whatever the company's code raises is this call's reason, never a traceback
        out = {"error": f"{type(exc).__name__}: {exc}"[:MAX_REASON]}
    os.write(answer, json.dumps(out).encode())  # NaN and the infinities go as they are: the server refuses them
    os._exit(0)  # no clean-up of the company's module: nothing it left behind runs after its answer


if __name__ == "__main__":
    main()
