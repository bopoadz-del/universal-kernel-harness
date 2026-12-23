"""Saved state: schema versions, migrations, tolerant loading, atomic writes, crash recovery, audit tamper detection."""

import json
import os

import pytest

from kharness.audit import AuditLog
from kharness.state import (
    SCHEMA_VERSION,
    CorruptStateError,
    StateError,
    atomic_write_all,
    atomic_write_text,
    migrate,
    read_state,
    write_state,
)

from .conftest import make_harness


def state_files(h):
    return {p.name: json.loads(p.read_text()) for p in h.state_dir.glob("*.json")}


def test_every_state_file_carries_its_schema_version(deployment):
    h, _, _ = make_harness(deployment, [])
    files = state_files(h)
    assert set(files) == {"formulas.json", "kernels.json", "permissions.json", "drafts.json", "users.json"}
    for name, doc in files.items():
        assert doc["schema_version"] == SCHEMA_VERSION and doc["kind"] == name.removesuffix(".json")


def test_migrate_v1_bare_list_to_current():
    doc = migrate([{"a": 1}], "formulas")
    assert doc == {"schema_version": 2, "kind": "formulas", "items": [{"a": 1}]}
    assert migrate(doc, "formulas") == doc
    with pytest.raises(StateError):
        migrate({"schema_version": "two", "items": []}, "formulas")
    with pytest.raises(StateError):
        migrate({"schema_version": 2, "kind": "kernels", "items": []}, "formulas")


def test_v1_state_files_boot_and_are_rewritten_as_current(deployment):
    h, _, _ = make_harness(deployment, [])
    for name in ("formulas.json", "kernels.json", "permissions.json"):
        p = h.state_dir / name
        p.write_text(json.dumps(json.loads(p.read_text())["items"]))  # what release 0.1 wrote
    h2, _, _ = make_harness(deployment, [])
    assert "regional_margin" in [k["name"] for k in h2.kernels.index("sara")]
    assert all(doc["schema_version"] == SCHEMA_VERSION for doc in state_files(h2).values())


def test_unknown_fields_in_state_do_not_stop_boot(deployment):
    h, _, _ = make_harness(deployment, [])
    for name, extra in (("formulas.json", "owner_team"), ("kernels.json", "tags")):
        p = h.state_dir / name
        doc = json.loads(p.read_text())
        doc["schema_version"] = SCHEMA_VERSION + 1  # written by a newer release, then rolled back
        for item in doc["items"]:
            item[extra] = "added later"
        p.write_text(json.dumps(doc))
    h2, _, _ = make_harness(deployment, [])
    assert h2.registry.get("enterprise.net_margin").version == 1
    assert "regional_margin" in [k["name"] for k in h2.kernels.index("sara")]


@pytest.mark.parametrize("name", ["formulas.json", "kernels.json", "permissions.json"])
def test_a_torn_state_file_stops_boot_and_stays_in_place(deployment, name):
    h, _, _ = make_harness(deployment, [])
    p = h.state_dir / name
    torn = p.read_text()[:25]  # a crash mid-write under the old non-atomic writer
    p.write_text(torn)
    with pytest.raises(CorruptStateError, match="allow_state_reset"):
        make_harness(deployment, [])
    assert p.read_text() == torn and not list(h.state_dir.glob(f"{name}.corrupt-*"))


@pytest.mark.parametrize("name", ["formulas.json", "kernels.json", "permissions.json"])
def test_with_reset_allowed_a_torn_state_file_is_moved_aside_audited_and_the_seed_used(deployment, name, caplog):
    h, _, _ = make_harness(deployment, [])
    p = h.state_dir / name
    p.write_text(p.read_text()[:25])
    h2, _, _ = make_harness(deployment, [], allow_state_reset=True)
    moved = list(h.state_dir.glob(f"{name}.corrupt-*"))
    assert len(moved) == 1 and moved[0].read_text().startswith("{")
    assert "regional_margin" in [k["name"] for k in h2.kernels.index("sara")]
    assert any("moved aside" in r.getMessage() for r in caplog.records)
    assert json.loads(p.read_text())["schema_version"] == SCHEMA_VERSION
    resets = [e["record"] for e in h2.audit.tail(50) if e["kind"] == "state_reset"]
    assert resets == [{"file": name, "moved_to": moved[0].name, "reason": resets[0]["reason"]}]
    assert resets[0]["reason"]


def test_atomic_write_never_leaves_a_partial_file(tmp_path, monkeypatch):
    p = tmp_path / "s.json"
    atomic_write_text(p, "old")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_text(p, "new content")
    assert p.read_text() == "old" and [x.name for x in tmp_path.iterdir()] == ["s.json"]


@pytest.mark.parametrize("fails_at", ["a.json", "b.json", "new.json"])
@pytest.mark.parametrize("step", ["replace", "fsync"])
def test_files_saved_together_change_together_or_not_at_all(tmp_path, monkeypatch, fails_at, step):
    old = {"a.json": "a1", "b.json": "b1"}
    for name, text in old.items():
        (tmp_path / name).write_text(text)
    real, calls = getattr(os, step), []

    def boom(*args):
        calls.append(args)
        hit = (
            str(args[-1]).endswith(fails_at)
            if step == "replace"
            else len(calls) == ["a", "b", "n"].index(fails_at[0]) + 1
        )
        if hit and "failed" not in calls:
            calls.append("failed")
            raise OSError("disk full")
        return real(*args)

    monkeypatch.setattr(os, step, boom)
    files = [(tmp_path / n, f"{n} second") for n in ("a.json", "new.json", "b.json")]
    with pytest.raises(OSError):
        atomic_write_all(files)
    assert {x.name: x.read_text() for x in tmp_path.iterdir()} == old
    atomic_write_all(files)
    assert {x.name: x.read_text() for x in tmp_path.iterdir()} == {p.name: text for p, text in files}


def test_read_state_missing_and_parse_failure(tmp_path):
    assert read_state(tmp_path / "none.json", "formulas", list) is None
    write_state(tmp_path / "f.json", "formulas", {"not": "a list"})

    def parse(items):
        if not isinstance(items, list):
            raise ValueError("list expected")
        return items

    with pytest.raises(CorruptStateError):
        read_state(tmp_path / "f.json", "formulas", parse)
    assert not list(tmp_path.glob("f.json.corrupt-*"))
    seen = []
    assert read_state(tmp_path / "f.json", "formulas", parse, lambda *a: seen.append(a)) is None
    assert list(tmp_path.glob("f.json.corrupt-*")) and seen[0][0] == tmp_path / "f.json"


def test_torn_final_audit_line_is_quarantined_and_recorded(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.append("answer", {"user": "a"})
    log.append("answer", {"user": "b"})
    with (tmp_path / "audit.jsonl").open("a") as fh:
        fh.write('{"ts": 1, "kind": "answer", "rec')  # crash mid-append
    reopened = AuditLog(tmp_path / "audit.jsonl")
    ok, n, msg = reopened.verify()
    assert ok and n == 3 and "quarantined" in msg
    last = reopened.tail(1)[0]
    assert last["kind"] == "audit_recovered" and last["record"]["torn_bytes"] == 32
    quarantined = list(tmp_path.glob("audit.jsonl.torn-*"))
    assert len(quarantined) == 1 and quarantined[0].read_text().startswith('{"ts": 1')
    reopened.append("answer", {"user": "c"})
    assert AuditLog(tmp_path / "audit.jsonl").verify()[0]


def test_harness_boots_on_torn_audit_log(deployment):
    h, _, _ = make_harness(deployment, [])
    h.audit.append("answer", {"user": "sara"})
    with h.audit.path.open("a") as fh:
        fh.write('{"partial"')
    h2, _, _ = make_harness(deployment, [])
    assert h2.audit.recovery and h2.audit.verify()[0]


def test_audit_tamper_detection(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for u in ("a", "b", "c"):
        log.append("answer", {"user": u, "answer": "x"})
    assert log.verify() == (True, 3, "intact")
    lines = path.read_text().splitlines()

    edited = json.loads(lines[1])
    edited["record"]["answer"] = "y"
    path.write_text("\n".join([lines[0], json.dumps(edited), lines[2]]) + "\n")
    assert log.verify() == (False, 2, "entry 2 was altered")

    path.write_text("\n".join([lines[0], lines[2]]) + "\n")  # deletion
    assert log.verify() == (False, 2, "entry 2 does not follow entry 1")

    path.write_text("\n".join([lines[1], lines[0], lines[2]]) + "\n")  # reordering
    assert not log.verify()[0]

    path.write_text("\n".join([lines[0], "not json", lines[2]]) + "\n")
    assert log.verify() == (False, 2, "entry 2 is not a valid audit record")
