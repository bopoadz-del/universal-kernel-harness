"""The supported Python floor is the version CI tests: pyproject, ruff, mypy, the workflows, the image and the
deploy script all name the same minor version."""

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def _floor() -> str:
    m = re.fullmatch(r">=(\d+\.\d+)", PYPROJECT["project"]["requires-python"])
    assert m, "requires-python is a single lower bound"
    return m.group(1)


def test_the_floor_is_the_tested_version():
    tested = set()
    for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        tested |= set(re.findall(r'python-version:\s*"([\d.]+)"', wf.read_text()))
    assert tested == {_floor()}


def test_lint_and_type_targets_match_the_floor():
    major, minor = _floor().split(".")
    assert PYPROJECT["tool"]["ruff"]["target-version"] == f"py{major}{minor}"
    assert PYPROJECT["tool"]["mypy"]["python_version"] == _floor()


def test_the_image_and_the_deploy_script_use_the_floor():
    assert re.search(rf"python:{re.escape(_floor())}-slim@sha256:[0-9a-f]{{64}}", (ROOT / "Dockerfile").read_text())
    m = re.search(r'^MIN_PYTHON="(\d+\.\d+)\.\d+"', (ROOT / "scripts" / "deploy_aws.sh").read_text(), re.M)
    assert m and m.group(1) == _floor()


# The package is also carried, as source, into products that run on this older version. It is not the floor of an
# installed wheel: CI tests the floor, and who carries the source runs these tests on their own version.
CARRIED_ON = (3, 11)


@pytest.mark.parametrize("path", sorted((ROOT / "kharness").rglob("*.py")), ids=lambda p: p.name)
def test_the_source_is_readable_on_the_version_products_carry_it_on(path):
    ast.parse(path.read_text(encoding="utf-8"), feature_version=CARRIED_ON)


def test_newer_syntax_is_seen():
    with pytest.raises(SyntaxError):
        ast.parse("def f[T](x: T) -> T: ...", feature_version=CARRIED_ON)
