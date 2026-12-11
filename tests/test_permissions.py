"""Permissions: folder rules cover every descendant, the most specific rule wins, and uncovered files are denied."""

import json

import pytest
from fastapi.testclient import TestClient

from kharness.api import create_app
from kharness.catalogue import ADMIN_PRINCIPAL, Catalogue, PermissionsManifest
from kharness.config import ConfigError
from kharness.harness import Harness, Settings, User, hash_token
from kharness.sandbox import Sandbox, SandboxError

from .conftest import make_harness

EVERYONE = {"owner": "it", "readers": ["*"], "data_class": "internal"}
HR = {"owner": "hrd", "readers": ["group:hr"], "data_class": "restricted"}
FIN = {"owner": "cfo", "readers": ["group:finance"], "data_class": "internal"}


def readers(rules: dict, path: str) -> list[str] | None:
    a = PermissionsManifest(rules).access_for(path)
    return None if a is None else a.readers


@pytest.mark.parametrize("folder_key", ["hr/*", "hr/", "hr/**", "hr"])
def test_folder_rule_covers_every_descendant_despite_a_broader_rule(folder_key):
    rules = {"*": EVERYONE, folder_key: HR}
    for path in ("hr/a.csv", "hr/sub/b.csv", "hr/sub/deeper/c.csv"):
        assert readers(rules, path) == ["group:hr"], (folder_key, path)
    assert readers(rules, "public/notes.md") == ["*"]
    assert readers(rules, "top.csv") == ["*"]
    # a folder name is not a prefix match on other names
    assert readers(rules, "hrx/leak.csv") == ["*"]


def test_most_specific_rule_wins():
    rules = {
        "**": EVERYONE,
        "hr/*": HR,
        "hr/public/*": EVERYONE,
        "hr/public/*.pdf": FIN,
        "hr/public/handbook.pdf": HR,
        "*/reports/*": FIN,
    }
    assert readers(rules, "hr/x.csv") == ["group:hr"]
    assert readers(rules, "hr/public/sub/notes.md") == ["*"]  # deeper folder beats shallower
    assert readers(rules, "hr/public/sub/slides.pdf") == ["group:finance"]  # file-name glob beats folder rule
    assert readers(rules, "hr/public/handbook.pdf") == ["group:hr"]  # exact path beats everything
    assert readers(rules, "sales/reports/q3/r.csv") == ["group:finance"]
    assert readers(rules, "hr/reports/r.csv") == ["group:finance"]  # two folders deep beats one


def test_equal_rank_rules_intersect_and_take_the_stricter_class():
    rules = {"data/*.csv": {"owner": "a", "readers": ["*", "group:x"], "data_class": "internal"}}
    rules["data/repo*"] = {"owner": "a", "readers": ["group:x"], "data_class": "confidential"}
    a = PermissionsManifest(rules).access_for("data/sub/report.csv")
    assert a is not None
    assert a.readers == ["group:x"] and a.data_class == "confidential"


def test_no_matching_rule_means_no_rule():
    assert readers({"finance/*": FIN}, "hr/x.csv") is None
    assert readers({"finance/a.csv": FIN}, "finance/b.csv") is None
    assert readers({}, "x.csv") is None


@pytest.mark.parametrize("key", ["/etc/x", "../up/*", "a//b", "hr/../x", ""])
def test_bad_rule_keys_are_rejected(key):
    with pytest.raises(ValueError, match="relative path"):
        PermissionsManifest({key: EVERYONE})


def test_uploads_follow_only_their_own_rules():
    m = PermissionsManifest({"*": EVERYONE})
    assert m.access_for("uploads/sara/b.csv") is None  # a shipped glob never opens an upload
    m.set("uploads/sara/b.csv", m.access_for("x.csv").__class__(owner="sara", readers=["sara"]))
    assert m.access_for("uploads/sara/b.csv").readers == ["sara"]


def build_tree(tmp_path, rules):
    root = tmp_path / "files"
    for rel in ("hr/sub/salaries.csv", "hr/top.csv", "public/menu.csv", "loose.csv"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("name,amount\nx,1\n")
    c = Catalogue(root, PermissionsManifest(rules))
    c.ingest_all()
    return c


def test_nested_restricted_file_is_hidden_from_everyone_else(tmp_path):
    c = build_tree(tmp_path, {"*": EVERYONE, "hr/*": HR})
    nested = c.file_id_for("hr/sub/salaries.csv")
    assert c.entries[nested].data_class == "restricted"
    assert not c.can_read(nested, "sara", {"finance"})
    assert c.can_read(nested, "omar", {"hr"})
    sb = Sandbox(c, "sara", {"finance"})
    with pytest.raises(SandboxError, match="no such file"):
        sb.read_rows(nested)
    assert all("hr/" not in h["path"] for h in sb.list_files())
    assert sb.grep("x") and all(h["file_id"] != nested for h in sb.grep("x"))


def test_file_without_rule_is_admin_only(tmp_path):
    c = build_tree(tmp_path, {"public/*": EVERYONE})
    loose = c.file_id_for("loose.csv")
    nested = c.file_id_for("hr/sub/salaries.csv")
    assert c.unmatched == {"loose.csv", "hr/top.csv", "hr/sub/salaries.csv"}
    for fid in (loose, nested):
        assert c.entries[fid].readers == [ADMIN_PRINCIPAL]
        assert not c.can_read(fid, "sara", {"finance", "hr"})
        assert c.can_read(fid, "omar", set(), admin=True)
    assert c.permitted("sara", set()) == {c.file_id_for("public/menu.csv")}


def test_api_hides_nested_restricted_file_and_lists_unruled_files_for_admins(deployment):
    (deployment / "files" / "hr" / "payroll" / "2026").mkdir(parents=True)
    (deployment / "files" / "hr" / "payroll" / "2026" / "oct.csv").write_text("employee,salary_sar\nA,50000\n")
    (deployment / "files" / "stray.csv").write_text("a,b\n1,2\n")
    rules = json.loads((deployment / "permissions.json").read_text())
    rules["*"] = EVERYONE
    (deployment / "permissions.json").write_text(json.dumps(rules))
    h, _, _ = make_harness(deployment, [])
    c = TestClient(create_app(h))
    sara = [f["path"] for f in c.get("/api/files", headers={"Authorization": "Bearer sara-token"}).json()]
    assert "hr/payroll/2026/oct.csv" not in sara and "finance/sales.csv" in sara and "stray.csv" in sara
    omar = [f["path"] for f in c.get("/api/files", headers={"Authorization": "Bearer omar-token"}).json()]
    assert "hr/payroll/2026/oct.csv" in omar
    status = c.get("/api/admin/status", headers={"Authorization": "Bearer omar-token"}).json()
    assert status["files_without_permission_rule"] == []


def test_upload_is_private_to_its_owner_even_under_a_broad_rule(deployment):
    rules = json.loads((deployment / "permissions.json").read_text())
    rules["**"] = EVERYONE
    (deployment / "permissions.json").write_text(json.dumps(rules))
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    entry, _ = h.upload(sara, "plan.csv", b"item,amount\nsteel,4500\n", [], "internal")
    assert entry is not None
    assert h.catalogue.can_read(entry.file_id, "sara", {"finance"})
    assert not h.catalogue.can_read(entry.file_id, "omar", {"hr"})
    # an upload shared with a group the uploader belongs to; nested upload paths are not reachable by others
    entry2, _ = h.upload(sara, "shared.csv", b"a,b\n1,2\n", ["finance", "hr"], "internal")
    assert entry2 is not None and entry2.readers == ["sara", "group:finance"]


def test_missing_manifest_fails_loudly_unless_allowed(tmp_path, deployment):
    data = tmp_path / "bare"
    (data / "files").mkdir(parents=True)
    (data / "files" / "x.csv").write_text("a\n1\n")
    users = {"omar": User("omar", "Omar", set(), hash_token("t"), admin=True), "sara": User("sara", "S", set(), "h")}
    h0, _, _ = make_harness(deployment, [])  # only for its router
    with pytest.raises(ConfigError, match=r"permissions manifest .* does not exist"):
        Harness(Settings("Acme", "s", data, users), h0.router)
    h = Harness(Settings("Acme", "s", data, users, allow_missing_permissions=True), h0.router)
    fid = h.catalogue.file_id_for("x.csv")
    assert not h.catalogue.can_read(fid, "sara", set())
    assert h.catalogue.can_read(fid, "omar", set(), admin=True)
