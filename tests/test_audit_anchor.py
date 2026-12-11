"""The audit log's anchored tail: deleting or truncating the newest entries is detected."""

import json

from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.audit import ZERO, AuditLog, _entry_hash

from .conftest import make_harness


def filled(tmp_path, n=4):
    log = AuditLog(tmp_path / "audit.jsonl")
    for i in range(n):
        log.append("answer", {"user": "a", "i": i})
    return log


def test_every_append_updates_the_anchor(tmp_path):
    log = filled(tmp_path, 3)
    anchor = json.loads((tmp_path / "audit.jsonl.anchor").read_text())
    assert anchor == {"entries": 3, "head": log.tail(1)[0]["hash"]}
    assert log.verify() == (True, 3, "intact")


def test_deleting_the_newest_entry_is_detected(tmp_path):
    log = filled(tmp_path)
    path = tmp_path / "audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:-1]) + "\n")  # a valid chain, one entry short
    ok, n, msg = log.verify()
    assert not ok and n == 3 and "anchor records 4 entries" in msg


def test_truncating_to_empty_or_removing_the_log_is_detected(tmp_path):
    log = filled(tmp_path)
    path = tmp_path / "audit.jsonl"
    path.write_text("")
    assert not log.verify()[0]
    path.unlink()
    ok, _, msg = log.verify()
    assert not ok and "missing" in msg


def test_rewritten_tail_is_detected(tmp_path):
    log = filled(tmp_path, 3)
    path = tmp_path / "audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:2]) + "\n")
    # a forged entry 3 that chains correctly, written without touching the anchor
    entry = {"ts": 1.0, "kind": "answer", "record": {"user": "x"}, "prev": json.loads(lines[1])["hash"]}
    entry["hash"] = _entry_hash(entry)
    with path.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")
    ok, _, msg = log.verify()
    assert not ok and "does not match the anchored head" in msg


def test_truncation_while_stopped_is_detected_on_restart_and_the_anchor_is_frozen(tmp_path):
    filled(tmp_path, 4)
    path = tmp_path / "audit.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:2]) + "\n")
    reopened = AuditLog(path)
    assert reopened.tail_error and "anchor records 4 entries" in reopened.tail_error
    reopened.append("answer", {"user": "b"})  # new appends must not paper over the cut
    reopened.append("answer", {"user": "c"})
    assert json.loads((tmp_path / "audit.jsonl.anchor").read_text())["entries"] == 4
    ok, _, msg = AuditLog(path).verify()
    assert not ok and "does not match the anchored head" in msg


def test_crash_between_line_and_anchor_write_is_not_a_false_alarm(tmp_path):
    log = filled(tmp_path, 3)
    anchor = (tmp_path / "audit.jsonl.anchor").read_text()
    log.append("answer", {"user": "late"})
    (tmp_path / "audit.jsonl.anchor").write_text(anchor)  # the anchor write after entry 4 never happened
    reopened = AuditLog(tmp_path / "audit.jsonl")
    assert reopened.tail_error is None
    assert reopened.verify() == (True, 4, "intact")
    assert json.loads((tmp_path / "audit.jsonl.anchor").read_text())["entries"] == 4


def test_missing_anchor_fails_verify_and_is_recreated_audibly_on_open(tmp_path):
    log = filled(tmp_path, 2)
    head = log.tail(1)[0]["hash"]
    (tmp_path / "audit.jsonl.anchor").unlink()
    ok, _, msg = log.verify()
    assert not ok and "anchor file is missing" in msg
    reopened = AuditLog(tmp_path / "audit.jsonl")
    assert reopened.anchor_created == {"entries": 2, "head": head}
    assert reopened.tail(1)[0]["kind"] == "audit_anchor_created"
    assert reopened.verify() == (True, 3, "intact")


def test_unreadable_anchor_is_a_failure(tmp_path):
    log = filled(tmp_path, 2)
    (tmp_path / "audit.jsonl.anchor").write_text("{not json")
    ok, _, msg = log.verify()
    assert not ok and "unreadable" in msg


def test_empty_log_and_zero_anchor(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    assert log.verify() == (True, 0, "empty")
    assert log.read_anchor() is None
    (tmp_path / "audit.jsonl.anchor").write_text(json.dumps({"entries": 0, "head": ZERO}))
    assert log.verify()[0]


def test_admin_status_exposes_the_anchor(deployment):
    h, _, _ = make_harness(deployment, [])
    h.audit.append("answer", {"user": "sara"})
    c = TestClient(create_app(h))
    audit = c.get("/api/admin/status", headers={"Authorization": "Bearer omar-token"}).json()["audit"]
    assert audit["intact"] is True
    assert audit["anchor"] == {"entries": audit["entries"], "head": h.audit.tail(1)[0]["hash"]}
    assert audit["tail_error"] is None
