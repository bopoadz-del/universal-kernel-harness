#!/usr/bin/env python3
"""Check the Dockerfile (and, with --image, the built image) for faults no other gate catches:

1. the service must run as a non-root user: the final stage's USER, and the built image's Config.User, must be a
   numeric uid that is not 0 read as a number ("0", "00", "000", "0:0", "00:00" and "root" are all root; an empty
   or missing user is root; any other name could map to root and is refused),
2. every `pip install` must check hashes (--require-hashes; nothing may turn hash checking off), in every stage and
   every spelling: pip found by its executable's base name (pip, pip3, pip3.12, /usr/local/bin/pip) or as
   `python -m pip`, with any options before the `install` subcommand (`pip --no-cache-dir install`), in shell-form
   RUN, exec-form RUN (a JSON array) and `sh -c "..."` scripts,
3. the HEALTHCHECK must probe the real liveness route (the path of the API's liveness endpoint, /api/health),
4. every FROM must name its image by digest (image@sha256:<64 hex>), after ARG defaults are substituted;
   a FROM that names an earlier build stage is not an image and needs none,
5. (--image) the built image must hold no packaging tool: pip, setuptools and wheel are absent from every
   site-packages directory of the runtime interpreter (checked by running the image's own python, as root,
   with `docker run --entrypoint python`), and no pip executable is on its PATH.

Usage: python scripts/check_image.py [--dockerfile Dockerfile] [--image NAME]
Exits 1 and prints one line per problem when a check fails. Standard library only, so CI can run it anywhere.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

LIVENESS_PATH = "/api/health"  # tests/test_dockerfile.py checks this is the API's real liveness route
ROOT_USERS = {"root"}  # user names that are uid 0; numeric uids are read as numbers
DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")
PACKAGING_TOOLS = ("pip", "setuptools", "wheel")  # setuptools also ships pkg_resources and _distutils_hack
_ARG_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_HASH_OFF = re.compile(r"--no-require-hashes|PIP_REQUIRE_HASHES\s*=\s*(0|false|no|off)\b", re.IGNORECASE)


def instructions(text: str) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) pairs, with line continuations joined and comments dropped."""
    out: list[tuple[str, str]] = []
    buf = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if line.startswith("#"):
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        word, _, rest = buf.partition(" ")
        out.append((word.upper(), rest.strip()))
        buf = ""
    if buf:
        word, _, rest = buf.partition(" ")
        out.append((word.upper(), rest.strip()))
    return out


def user_uid(user: str | None) -> int | None:
    """The uid a USER value (Dockerfile USER, or an image's Config.User) runs as; None when it cannot be told.

    Empty (no USER) is root, uid 0. The user part is read numerically: "0", "00", "000", "0:0" and "00:00" are all
    uid 0. A name is resolved only when it is root (uid 0); any other name could map to any uid, so it is None.
    """
    if user is None or not user.strip():
        return 0
    name = user.strip().strip("\"'").split(":", 1)[0].strip()
    if name.isascii() and name.isdigit():
        return int(name)
    if name in ROOT_USERS:
        return 0
    return None


def _user_problem(user: str | None, where: str) -> str | None:
    if user is None or not user.strip():
        return f"{where}: no USER, so the container runs as root"
    uid = user_uid(user)
    if uid == 0:
        return f"{where}: USER {user} runs as root (uid 0)"
    if uid is None:
        return f"{where}: USER {user} is not a numeric uid (a name can map to root)"
    return None


def _health_paths(cmd: str) -> list[str]:
    return re.findall(r"/api/[A-Za-z0-9_/-]+", cmd)


def _expand(value: str, args: dict[str, str]) -> str:
    """Substitute ${NAME}, ${NAME:-default} and $NAME from ARG defaults (an unknown name expands to "")."""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if name in args:
            return args[name]
        default = re.match(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}", m.group(0))
        return default.group(1) if default else ""

    return _ARG_REF.sub(sub, value)


def from_problems(text: str) -> list[str]:
    """Every FROM must pin its image by @sha256 digest (ARG defaults declared before the first FROM substituted)."""
    problems: list[str] = []
    global_args: dict[str, str] = {}
    stages: set[str] = set()
    seen_from = False
    for word, args in instructions(text):
        if word == "ARG" and not seen_from:
            for decl in shlex.split(args):
                name, sep, default = decl.partition("=")
                global_args[name] = default if sep else global_args.get(name, "")
        elif word == "FROM":
            seen_from = True
            tokens = [t for t in args.split() if not t.startswith("--")]
            if not tokens:
                problems.append("FROM names no image")
                continue
            image = _expand(tokens[0], global_args)
            alias = tokens[2].lower() if len(tokens) >= 3 and tokens[1].lower() == "as" else None
            if image.lower() in stages or image == "scratch":
                pass  # an earlier stage of this build, or the empty image: nothing to pin
            elif not DIGEST_REF.search(image):
                problems.append(f"FROM {tokens[0]} (= {image or 'nothing'}) is not pinned by @sha256 digest")
            if alias:
                stages.add(alias)
    return problems


_PIP_EXE = re.compile(r"^pip(?:\d+(?:\.\d+)*)?$")  # pip, pip3, pip3.12 (by base name: /usr/local/bin/pip too)
_SHELLS = re.compile(r"^(?:sh|bash|dash|ash|zsh|ksh)$")
# pip's general options that take a value as the next word (`pip --cache-dir /x install ...`); `--opt=value` and
# flags need no entry. An unknown option before the subcommand is skipped as a flag.
_PIP_VALUE_OPTIONS = frozenset(
    {
        "--python",
        "--log",
        "--log-file",
        "--proxy",
        "--retries",
        "--timeout",
        "--exists-action",
        "--trusted-host",
        "--cert",
        "--client-cert",
        "--cache-dir",
        "--use-feature",
        "--use-deprecated",
        "--keyring-provider",
        "--resume-retries",
    }
)
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")", ";;", "\n"})


def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _shell_commands(script: str) -> list[list[str]]:
    """The simple commands of a shell script, as word lists split at ;, &&, ||, |, & and newlines."""
    lex = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        words = list(lex)
    except ValueError:  # an unbalanced quote: fall back to plain words, still split at the operators
        words = re.sub(r"(&&|\|\||;|\||&)", r" \1 ", script).split()
    commands: list[list[str]] = [[]]
    for w in words:
        if w in _SHELL_OPERATORS or set(w) <= set("&|;()"):
            commands.append([])
        else:
            commands[-1].append(w)
    return [c for c in commands if c]


def _pip_subcommand(args: list[str]) -> tuple[str | None, list[str]]:
    """pip's subcommand and the words after it, skipping the general options written before it."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a.startswith("-"):
            i += 2 if (a in _PIP_VALUE_OPTIONS and "=" not in a) else 1
            continue
        return a, args[i + 1 :]
    return None, []


def _pip_calls(argv: list[str]) -> list[tuple[str | None, list[str]]]:
    """Every pip invocation in one command's words: (subcommand, all pip arguments)."""
    calls: list[tuple[str | None, list[str]]] = []
    for i, w in enumerate(argv):
        pip_args: list[str] | None = None
        if _PIP_EXE.match(_base(w)) and not (i > 0 and argv[i - 1] == "-m"):
            pip_args = argv[i + 1 :]
        elif w == "-m" and i + 1 < len(argv) and _PIP_EXE.match(argv[i + 1]):
            pip_args = argv[i + 2 :]
        elif re.fullmatch(r"-m(pip(?:\d+(?:\.\d+)*)?)", w):
            pip_args = argv[i + 1 :]
        if pip_args is not None:
            sub, _ = _pip_subcommand(pip_args)
            calls.append((sub, pip_args))
    return calls


def _command_installs(argv: list[str], depth: int = 0) -> list[tuple[str, bool]]:
    """(command shown, hash-checked) for every `pip install` in one command, following `sh -c "script"`."""
    out: list[tuple[str, bool]] = []
    if depth < 5:
        for i, w in enumerate(argv[:-1]):
            if _SHELLS.match(_base(w)) and argv[i + 1] == "-c" and i + 2 < len(argv):
                for cmd in _shell_commands(argv[i + 2]):
                    out += _command_installs(cmd, depth + 1)
                return out
    for sub, pip_args in _pip_calls(argv):
        if sub == "install":
            out.append((" ".join(argv), "--require-hashes" in pip_args))
    return out


def unhashed_pip_installs(run_args: str) -> list[str]:
    """Every `pip install` in a RUN instruction's arguments that does not pass --require-hashes.

    Shell form is split into its commands; exec form (a JSON array, after any RUN flags such as --mount) is read as
    the command's own words. pip is matched by the base name of the executable (pip, pip3, pip3.12, a full path) or
    as `python -m pip`, and options written before the subcommand are skipped.
    """
    rest = run_args.strip()
    while rest.startswith("--"):  # RUN flags: --mount=..., --network=..., --security=...
        _, _, rest = rest.partition(" ")
        rest = rest.strip()
    commands: list[list[str]]
    if rest.startswith("["):
        try:
            argv = json.loads(rest)
        except ValueError:
            argv = None
        # not valid JSON (or not a list of words): Docker runs it with the shell
        exec_form = isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        commands = [argv] if exec_form else _shell_commands(rest)
    else:
        commands = _shell_commands(rest)
    found: list[str] = []
    for cmd in commands:
        found += [shown for shown, hashed in _command_installs(cmd) if not hashed]
    return found


def check_dockerfile(text: str) -> list[str]:
    problems: list[str] = from_problems(text)
    final_user: str | None = None
    healthchecks: list[str] = []
    for word, args in instructions(text):
        if word == "FROM":
            final_user = None  # a new stage starts as root again
            healthchecks = []
        elif word == "USER":
            final_user = args
        elif word == "HEALTHCHECK":
            healthchecks.append(args)
        elif word in ("RUN", "ENV", "ARG") and _HASH_OFF.search(args):
            problems.append(f"{word} turns pip hash checking off: {args[:80]}")
        if word == "RUN":
            problems += [f"pip install without --require-hashes: {cmd[:100]}" for cmd in unhashed_pip_installs(args)]
    if (p := _user_problem(final_user, "Dockerfile final stage")) is not None:
        problems.append(p)
    if not healthchecks:
        problems.append("Dockerfile final stage has no HEALTHCHECK")
    for hc in healthchecks:
        paths = _health_paths(hc)
        if paths != [LIVENESS_PATH]:
            problems.append(
                f"HEALTHCHECK probes {paths or 'no API route'}, expected the liveness route {LIVENESS_PATH}"
            )
    return problems


def check_image_config(config: dict) -> list[str]:
    """Checks on `docker image inspect` output (the image's .Config)."""
    problems = []
    if (p := _user_problem(str(config.get("User") or ""), "image")) is not None:
        problems.append(p)
    test = (config.get("Healthcheck") or {}).get("Test") or []
    paths = _health_paths(" ".join(test))
    if paths != [LIVENESS_PATH]:
        problems.append(f"image HEALTHCHECK probes {paths or 'nothing'}, expected {LIVENESS_PATH}")
    return problems


# Run inside the image by its own interpreter: prints JSON {"site": [...], "found": [...], "on_path": [...]}.
_PROBE = """
import json, os, shutil, site, sys, sysconfig
dirs = set(site.getsitepackages() if hasattr(site, "getsitepackages") else [])
dirs.update(p for p in (sysconfig.get_paths().get("purelib"), sysconfig.get_paths().get("platlib")) if p)
dirs.update(p for p in sys.path if p.endswith(("site-packages", "dist-packages")))
found = []
for d in sorted(dirs):
    try:
        names = os.listdir(d)
    except OSError:
        continue
    for n in names:
        base = n.split("-")[0].split(".")[0].lower()
        if base in TOOLS or base in ("pkg_resources", "_distutils_hack", "distutils"):
            found.append(os.path.join(d, n))
on_path = [shutil.which(t) for t in ("pip", "pip3", "wheel") if shutil.which(t)]
print(json.dumps({"site": sorted(dirs), "found": sorted(found), "on_path": on_path}))
"""


def probe_problems(report: dict) -> list[str]:
    """Problems in the probe's report: any packaging tool left in site-packages or on PATH."""
    problems = []
    if not report.get("site"):
        problems.append("image probe found no site-packages directory to inspect")
    for path in report.get("found") or []:
        problems.append(f"image holds a packaging tool in its runtime site-packages: {path}")
    for path in report.get("on_path") or []:
        problems.append(f"image has a packaging tool on PATH: {path}")
    return problems


def check_image_contents(image: str) -> list[str]:
    """Run the image's own python (as root, so nothing is hidden by permissions) and list its packaging tools."""
    code = f"TOOLS = {PACKAGING_TOOLS!r}\n" + _PROBE
    out = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "python", image, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        return [f"could not inspect the contents of {image}: {out.stderr.strip()[:300]}"]
    try:
        report = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [f"image probe printed no report: {out.stdout[:200]!r}"]
    return probe_problems(report)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dockerfile", default=str(Path(__file__).resolve().parents[1] / "Dockerfile"))
    ap.add_argument("--image", help="also inspect this built image")
    args = ap.parse_args(argv)
    problems = check_dockerfile(Path(args.dockerfile).read_text(encoding="utf-8"))
    if args.image:
        out = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config}}", args.image],
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            problems.append(f"docker image inspect {args.image} failed: {out.stderr.strip()}")
        else:
            problems += check_image_config(json.loads(out.stdout))
            problems += check_image_contents(args.image)
    for p in problems:
        print("FAIL:", p)
    if not problems:
        print(
            "OK: digest-pinned base images, non-root user, hash-checked pip installs, liveness healthcheck"
            + (" (image too: config, and no pip/setuptools/wheel inside)" if args.image else "")
        )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
