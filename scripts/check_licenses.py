#!/usr/bin/env python3
"""Check that every pinned dependency is installed at its locked version under a licence compatible with
distributing kharness as proprietary software (permissive licences, plus MPL-2.0 used unmodified).

Usage: python scripts/check_licenses.py requirements.lock [more lockfiles]
Exits 1 when a dependency has a disallowed or unknown licence, or is installed at another version.
"""

from __future__ import annotations

import importlib.metadata as md
import re
import sys
from pathlib import Path

# permissive licences only; CNRI-Python (regex) and MIT-0 (cfn-lint) are OSI-approved permissive licences
ALLOWED = {
    "MIT",
    "MIT-0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "Apache-2.0",
    "PSF-2.0",
    "CNRI-Python",
    "ISC",
    "MPL-2.0",
    "Unlicense",
}
CLASSIFIERS = {
    "MIT License": "MIT",
    "BSD License": "BSD-3-Clause",
    "Apache Software License": "Apache-2.0",
    "Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "Python Software Foundation License": "PSF-2.0",
    "ISC License (ISCL)": "ISC",
}
ALIASES = {
    "PSFL": "PSF-2.0",
    "MIT LICENSE": "MIT",
    "BSD": "BSD-3-Clause",
    "APACHE 2.0": "Apache-2.0",
    "APACHE-2.0": "Apache-2.0",
}
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)")


def licence_of(dist: md.Distribution) -> str:
    meta = dist.metadata
    expr = meta.get("License-Expression")
    if expr:
        return expr.strip()
    text = (meta.get("License") or "").strip()
    if text and "\n" not in text and len(text) < 60:
        return ALIASES.get(text.upper(), text)
    for c in meta.get_all("Classifier") or []:
        if c.startswith("License :: OSI Approved :: "):
            name = c.rsplit(" :: ", 1)[1]
            if name in CLASSIFIERS:
                return CLASSIFIERS[name]
    return "UNKNOWN"


def allowed(expr: str) -> bool:
    expr = expr.strip().strip("()")
    if " OR " in expr:
        return any(allowed(p) for p in expr.split(" OR "))
    if " AND " in expr:
        return all(allowed(p) for p in expr.split(" AND "))
    return expr in ALLOWED


def main(paths: list[str]) -> int:
    problems = []
    checked = 0
    for path in paths:
        for line in Path(path).read_text().splitlines():
            m = PIN.match(line)
            if not m:
                continue
            name, version = m.groups()
            try:
                dist = md.distribution(name)
            except md.PackageNotFoundError:
                print(f"skip  {name}=={version}: not installed on this platform")
                continue
            checked += 1
            lic = licence_of(dist)
            ok = allowed(lic)
            print(f"{'ok   ' if ok else 'FAIL '} {name}=={dist.version}: {lic}")
            if dist.version != version:
                problems.append(f"{name} is installed at {dist.version}, locked at {version}")
            if not ok:
                problems.append(f"{name}: licence {lic!r} is not on the allowed list")
    if not checked:
        problems.append("no locked dependency is installed")
    for p in problems:
        print("FAIL:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or ["requirements.lock"]))
