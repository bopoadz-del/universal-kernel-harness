"""State migration both ways: v1 files are backed up before the upgrade, and `migrate-state --down` gives a
release 0.1.0 files it can load."""

import json
from dataclasses import dataclass, field

import pytest

from kharness import cli
from kharness.state import (
    SCHEMA_VERSION,
    STATE_FILES,
    StateError,
    downgrade_state_dir,
    to_v1,
    upgrade_state_dir,
)

from .conftest import make_harness
from .test_hardening import write_cfg

NAMES = ("formulas.json", "kernels.json", "permissions.json")


# The record shapes release 0.1.0 loaded with Formula(**d) / Kernel(**d): any field it did not know was a TypeError.
@dataclass
class V1Input:
    name: str
    unit: str
    min: float | None = None
    max: float | None = None


@dataclass
class V1Test:
    inputs: dict
    expected: float
    tolerance: float = 1e-9


@dataclass
class V1Formula:
    name: str
    namespace: str
    quantity: str
    unit: str
    inputs: list
    expression: str
    tests: list
    author: str
    version: int = 1
    status: str = "active"
    review_note: str = ""


@dataclass
class V1Example:
    formula: str
    inputs: dict
    expected: float
    tolerance: float = 1e-6


@dataclass
class V1Kernel:
    name: str
    purpose: str
    when_to_use: str
    steps: list
    examples: list
    layer: str
    author: str
    owner: str | None = None
    version: int = 1
    approval_hash: str = ""
    status: str = "draft"
    flag_note: str = ""
    uses: int = 0
    last_used: float = 0.0
    created: float = field(default=0.0)


def load_like_release_0_1(state_dir):
    """What kharness 0.1.0 did with each state file: json.loads and build its records, strictly."""
    formulas = json.loads((state_dir / "formulas.json").read_text())
    for d in formulas:
        d = dict(d)
        d["inputs"] = [V1Input(**i) for i in d["inputs"]]
        d["tests"] = [V1Test(**t) for t in d["tests"]]
        V1Formula(**d)
    kernels = json.loads((state_dir / "kernels.json").read_text())
    for d in kernels:
        d = dict(d)
        d["examples"] = [V1Example(**e) for e in d["examples"]]
        V1Kernel(**d)
    perms = json.loads((state_dir / "permissions.json").read_text())
    assert isinstance(perms, dict)
    return formulas, kernels, perms


def make_v1(h):
    """Write each state file the way release 0.1.0 did: the bare items, with only the fields it knew."""
    for name in NAMES:
        p = h.state_dir / name
        p.write_text(json.dumps(to_v1(STATE_FILES[name], json.loads(p.read_text())["items"])))


def test_current_state_crashes_the_old_loader_and_down_fixes_it(deployment):
    h, _, _ = make_harness(deployment, [])
    h.upload(h.settings.users["sara"], "b.csv", b"a,b\n1,2\n", [], "internal")
    with pytest.raises((TypeError, KeyError, AttributeError, ValueError)):
        load_like_release_0_1(h.state_dir)
    lines = downgrade_state_dir(h.state_dir)
    assert all("rewritten as version 1 from version 2" in line for line in lines)
    formulas, kernels, perms = load_like_release_0_1(h.state_dir)
    assert [f["name"] for f in formulas] == ["net_margin"] and kernels[0]["name"] == "regional_margin"
    assert "uploads/sara/b.csv" in perms
    for name in NAMES:
        assert json.loads((h.state_dir / f"{name}.v2.bak").read_text())["schema_version"] == 2


def test_down_strips_fields_the_old_release_does_not_know(deployment):
    h, _, _ = make_harness(deployment, [])
    for name in ("formulas.json", "kernels.json"):
        p = h.state_dir / name
        doc = json.loads(p.read_text())
        for item in doc["items"]:
            item["added_later"] = 1
        p.write_text(json.dumps(doc))
    downgrade_state_dir(h.state_dir)
    load_like_release_0_1(h.state_dir)


def test_v1_files_are_backed_up_before_the_upgrade_and_can_be_restored(deployment):
    h, _, _ = make_harness(deployment, [])
    make_v1(h)
    originals = {n: (h.state_dir / n).read_text() for n in NAMES}
    h2, _, _ = make_harness(deployment, [])
    for name in NAMES:
        assert (h2.state_dir / f"{name}.v1.bak").read_text() == originals[name]
        assert json.loads((h2.state_dir / name).read_text())["schema_version"] == SCHEMA_VERSION
    lines = downgrade_state_dir(h2.state_dir, from_backup=True)
    assert all("restored from" in line for line in lines)
    for name in NAMES:
        assert (h2.state_dir / name).read_text() == originals[name]
    load_like_release_0_1(h2.state_dir)
    # and back up again: the current release boots on the restored files
    h3, _, _ = make_harness(deployment, [])
    assert "regional_margin" in [k["name"] for k in h3.kernels.index("sara")]


def test_from_backup_without_a_backup_fails_cleanly(deployment):
    h, _, _ = make_harness(deployment, [])
    with pytest.raises(StateError, match=r"v1\.bak does not exist"):
        downgrade_state_dir(h.state_dir, from_backup=True)


def test_down_refuses_a_newer_schema(deployment):
    h, _, _ = make_harness(deployment, [])
    p = h.state_dir / "formulas.json"
    doc = json.loads(p.read_text())
    doc["schema_version"] = SCHEMA_VERSION + 1
    p.write_text(json.dumps(doc))
    with pytest.raises(StateError, match="only knows up to"):
        downgrade_state_dir(h.state_dir)


def test_upgrade_state_dir_backs_up_and_rewrites(deployment):
    h, _, _ = make_harness(deployment, [])
    make_v1(h)
    lines = upgrade_state_dir(h.state_dir)
    assert all("upgraded from version 1" in line for line in lines)
    assert all((h.state_dir / f"{n}.v1.bak").exists() for n in NAMES)
    assert all("already version 2" in line for line in upgrade_state_dir(h.state_dir))


def test_migrate_state_command(tmp_path, deployment, monkeypatch, capsys):
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(tmp_path / "st"))
    path = write_cfg(tmp_path, deployment)
    from kharness.harness import load_config

    load_config(path)
    with pytest.raises(SystemExit) as e:
        cli.main(["migrate-state", "--config", str(path), "--from-backup"])
    assert e.value.code == 2 and "only goes with --down" in capsys.readouterr().err
    cli.main(["migrate-state", "--config", str(path), "--down"])
    assert "rewritten as version 1" in capsys.readouterr().out
    load_like_release_0_1(tmp_path / "st")
    cli.main(["migrate-state", "--config", str(path)])
    assert "upgraded from version 1" in capsys.readouterr().out
    assert json.loads((tmp_path / "st" / "kernels.json").read_text())["schema_version"] == SCHEMA_VERSION
