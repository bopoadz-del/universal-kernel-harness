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
    # permissive licences of the native libraries bundled in pypdfium2's wheels (see REVIEWED)
    "Zlib",
    "Libpng",
    "IJG",
    "FTL",
    "libtiff",
    "Unicode-3.0",
    "BSL-1.0",
    "HPND",
    "Apache-2.0 WITH LLVM-exception",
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
# Packages whose metadata gives a free-text licence that was read by hand: the exact text the reviewed version
# declares, and the SPDX expression of what its wheel ships. A different text (a new release) fails until reviewed.
REVIEWED = {
    # pypdfium2: its own code BSD-3-Clause or Apache-2.0; the PDFium binary bundles abseil, highway, LLVM libc
    # (Apache-2.0 / with LLVM exception), libopenjpeg (BSD-2-Clause), fast_float, simdutf, harfbuzz, lcms
    # (MIT), zlib, libpng, libjpeg-turbo (IJG, BSD-3-Clause), FreeType (FTL), libtiff, ICU (Unicode-3.0),
    # dragonbox (BSL-1.0) and Anti-Grain Geometry 2.3 (a permission notice, HPND)
    "pypdfium2": (
        "BSD-3-Clause, Apache-2.0, dependency licenses",
        "(BSD-3-Clause OR Apache-2.0) AND Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND MIT"
        " AND Zlib AND Libpng AND IJG AND FTL AND libtiff AND Unicode-3.0 AND BSL-1.0 AND HPND",
    ),
}
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)")


def licence_of(dist: md.Distribution) -> str:
    meta = dist.metadata
    reviewed = REVIEWED.get((meta.get("Name") or "").lower())
    if reviewed and (meta.get("License") or "").strip() == reviewed[0]:
        return reviewed[1]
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


def _strip_groups(expr: str) -> str:
    """The expression with every parenthesised group blanked out, so only top-level operators remain."""
    out, depth = [], 0
    for ch in expr:
        depth += ch == "("
        out.append(ch if depth == 0 else " ")
        depth -= ch == ")"
    return "".join(out)


def _top_level(expr: str, op: str) -> list[str]:
    """Split at the top-level occurrences of `op` (never inside parentheses)."""
    flat, parts, start = _strip_groups(expr), [], 0
    i = flat.find(op)
    while i != -1:
        parts.append(expr[start:i])
        start = i + len(op)
        i = flat.find(op, start)
    parts.append(expr[start:])
    return parts


def allowed(expr: str) -> bool:
    """SPDX expression check: OR binds looser than AND, parentheses group, WITH stays part of its licence."""
    expr = expr.strip()
    while expr.startswith("(") and expr.endswith(")") and not _strip_groups(expr).strip():
        expr = expr[1:-1].strip()
    flat = _strip_groups(expr)
    if " OR " in flat:
        return any(allowed(p) for p in _top_level(expr, " OR "))
    if " AND " in flat:
        return all(allowed(p) for p in _top_level(expr, " AND "))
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
