"""The package declares its licence, and the dependency licence gate rejects what it must."""

import runpy
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
check = runpy.run_path(str(ROOT / "scripts" / "check_licenses.py"))


def test_package_declares_proprietary_licence():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "LicenseRef-Proprietary" and project["license-files"] == ["LICENSE"]
    assert "All rights reserved" in (ROOT / "LICENSE").read_text()


def test_licence_expressions():
    allowed = check["allowed"]
    for ok in ("MIT", "BSD-3-Clause", "Apache-2.0 OR BSD-2-Clause", "MPL-2.0", "PSF-2.0"):
        assert allowed(ok), ok
    for bad in ("GPL-3.0-only", "AGPL-3.0", "UNKNOWN", "MIT AND GPL-2.0", "SSPL-1.0"):
        assert not allowed(bad), bad


def test_installed_runtime_dependencies_pass(tmp_path):
    lock = tmp_path / "one.lock"
    import importlib.metadata as md

    lock.write_text(f"pydantic=={md.version('pydantic')} \\\n    --hash=sha256:00\n")
    assert check["main"]([str(lock)]) == 0
    lock.write_text("pydantic==0.0.1\n")
    assert check["main"]([str(lock)]) == 1


def test_grouped_expressions_and_reviewed_free_text():
    allowed = check["allowed"]
    assert allowed("(MIT OR GPL-3.0-only) AND BSD-3-Clause")
    assert allowed("Apache-2.0 WITH LLVM-exception AND (BSD-3-Clause OR Apache-2.0)")
    for bad in ("(GPL-3.0-only OR AGPL-3.0) AND MIT", "MIT AND (GPL-2.0)", "GPL-2.0 WITH Classpath-exception-2.0"):
        assert not allowed(bad), bad
    # a free-text licence counts only as the exact text that was reviewed; any other text stays unknown
    name, (text, expression) = next(iter(check["REVIEWED"].items()))
    assert allowed(expression)

    class Dist:
        def __init__(self, licence):
            self.metadata = {"Name": name, "License": licence}

    assert check["licence_of"](Dist(text)) == expression
    assert not allowed(check["licence_of"](Dist(text + " and more")))
