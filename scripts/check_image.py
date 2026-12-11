#!/usr/bin/env python3
"""Check the Dockerfile (and, with --image, the built image's config) for three faults no other gate catches:

1. the service must run as a non-root user (USER in the final stage: a non-zero numeric uid, not root),
2. every `pip install` must check hashes (--require-hashes; nothing may turn hash checking off),
3. the HEALTHCHECK must probe the real liveness route (the path of the API's liveness endpoint, /api/health).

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
ROOT_USERS = {"root", "0"}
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


def _user_problem(user: str | None, where: str) -> str | None:
    if not user:
        return f"{where}: no USER, so the container runs as root"
    name = user.split(":", 1)[0].strip()
    if name in ROOT_USERS:
        return f"{where}: USER {user} runs as root"
    if not name.isdigit():
        return f"{where}: USER {user} is not a numeric uid (a name can map to root)"
    return None


def _health_paths(cmd: str) -> list[str]:
    return re.findall(r"/api/[A-Za-z0-9_/-]+", cmd)


def check_dockerfile(text: str) -> list[str]:
    problems: list[str] = []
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
    if (p := _user_problem(config.get("User") or None, "image")) is not None:
        problems.append(p)
    test = (config.get("Healthcheck") or {}).get("Test") or []
    paths = _health_paths(" ".join(test))
    if paths != [LIVENESS_PATH]:
        problems.append(f"image HEALTHCHECK probes {paths or 'nothing'}, expected {LIVENESS_PATH}")
    return problems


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
    for p in problems:
        print("FAIL:", p)
    if not problems:
        print(
            "OK: non-root user, hash-checked pip installs, liveness healthcheck"
            + (" (image too)" if args.image else "")
        )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
