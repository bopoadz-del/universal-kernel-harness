#!/usr/bin/env python3
"""Check the Dockerfile (and, with --image, the built image) for faults no other gate catches:

1. the service must run as a non-root user: the final stage's USER, and the built image's Config.User, must be a
   numeric uid that is not 0 read as a number ("0", "00", "000", "0:0", "00:00" and "root" are all root; an empty
   or missing user is root; any other name could map to root and is refused),
2. every `pip install` must check hashes (--require-hashes; nothing may turn hash checking off),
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
            for part in re.split(r"&&|;|\|\|", args):
                try:
                    tokens = shlex.split(part)
                except ValueError:
                    tokens = part.split()
                for i, tok in enumerate(tokens):
                    is_pip = tok in ("pip", "pip3") or (tok == "-m" and i + 1 < len(tokens) and tokens[i + 1] == "pip")
                    rest = tokens[i + 1 :] if tok != "-m" else tokens[i + 2 :]
                    if is_pip and rest[:1] == ["install"] and "--require-hashes" not in rest:
                        problems.append(f"pip install without --require-hashes: {part.strip()[:100]}")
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
