"""Uploaded files: a file that cannot be read never replaces a good one; owners replace, share and delete their own."""

import io
import json
import threading

import openpyxl
import pytest
from fastapi.testclient import TestClient

import kharness.catalogue as catalogue_module
from kharness.api import create_app
from kharness.harness import Limits, User, hash_token
from kharness.sandbox import Sandbox, SandboxError

from .conftest import make_harness
from .test_api import OMAR, SARA, client
from .test_end_to_end import SCOPE_OK

V1 = b"region,revenue\nNorth,1200\n"
V2 = b"region,revenue\nNorth,1500\nSouth,300\n"


def put(c, headers, name, data, **form):
    return c.post("/api/files", headers=headers, files={"file": (name, data)}, data=form)


def paths(c, headers):
    return [f["path"] for f in c.get("/api/files", headers=headers).json()]


def rows(h, fid):
    return [[cell.value for cell in row] for row in h.catalogue.parsed[fid].tables[0].rows]


def content(h, fid):
    pf = h.catalogue.parsed[fid]
    return [pf.version, [t.rows for t in pf.tables], [p.text for p in pf.paragraphs]]


def xlsx(value):
    wb = openpyxl.Workbook()
    wb.active.append(["item", "amount"])
    wb.active.append(["steel", value])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _empty_book():
    buf = io.BytesIO()
    openpyxl.Workbook().save(buf)
    return buf.getvalue()


EMPTY_BOOK = _empty_book()


@pytest.mark.parametrize(
    ("name", "good", "bad", "kept"),
    [
        ("plan.csv", V1, b"", [["North", 1200]]),
        ("plan.xlsx", xlsx(4500), b"not a workbook", [["steel", 4500]]),
        ("plan.json", b'[{"a": 7}]', b"{broken", [[7]]),
        ("plan.json", b'[{"a": 8}]', b"[]", None),
        ("plan.csv", V1, b"\n , \n", [["North", 1200]]),
        ("plan.csv", V1, xlsx(1), [["North", 1200]]),  # another kind of file under this name
        ("plan.tsv", b"a\tb\n1\t2\n", "a\tb\n3\t4\n".encode("utf-16-le"), [[1, 2]]),  # no byte-order mark
        ("plan.xlsx", xlsx(4500), EMPTY_BOOK, [["steel", 4500]]),
        ("note.txt", b"Pay 1,200 by May", b" \n\n ", None),
        ("note.md", b"Pay 1,200 by May", b"\x89PNG\0\0", None),
        ("note.md", b"Pay 1,200 by May", b"%PDF-1.7\n\xe2\xe3\xcf\xd3\n\x02\x13stream", None),  # no zero byte in it
    ],
)
def test_a_file_that_cannot_be_read_never_replaces_the_good_one(deployment, name, good, bad, kept):
    c, h, _ = client(deployment)
    fid = put(c, SARA, name, good, share_groups="finance").json()["file_id"]
    stored, before = h.state_dir / "uploads" / "sara" / name, content(h, fid)
    for refused in (put(c, SARA, name, bad), c.put(f"/api/files/{fid}", headers=SARA, files={"file": (name, bad)})):
        assert refused.status_code == 422 and "parse failed" in refused.json()["detail"]
        assert stored.read_bytes() == good and content(h, fid) == before
        assert kept is None or rows(h, fid) == kept
        assert h.catalogue.entry(fid).readers == ["sara", "group:finance"]  # its sharing is untouched too
        assert f"uploads/sara/{name}" not in h.catalogue.failure_list()  # the stored file still serves
    assert [p.name for p in stored.parent.iterdir()] == [name]  # nothing half-written is left behind
    again, _, _ = make_harness(deployment, [])  # and after a restart it is still there
    assert content(again, fid) == before


def test_a_new_file_that_cannot_be_read_is_not_stored_and_is_listed_for_the_admin(deployment):
    c, h, _ = client(deployment)
    for name, data, why in (
        ("x.exe", b"MZ", "unsupported file type .exe"),
        ("x.xlsx", b"MZ", "parse failed"),
        ("x.csv", b"", "the file is empty"),
        ("x.tsv", b"", "the file is empty"),
    ):
        assert put(c, SARA, name, data).status_code == 422
        assert not (h.state_dir / "uploads" / "sara" / name).exists()
        assert why in c.get("/api/admin/status", headers=OMAR).json()["parse_failures"][f"uploads/sara/{name}"]
    assert put(c, SARA, "x.xlsx", xlsx(1)).status_code == 200  # a good one clears the entry
    assert "uploads/sara/x.xlsx" not in h.catalogue.failure_list()


@pytest.mark.parametrize("sharing", ["", "finance"])
def test_replace_keeps_the_name_the_sharing_and_the_class(deployment, sharing):
    c, h, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1, share_groups=sharing, data_class="confidential").json()["file_id"]
    before = h.catalogue.entry(fid)
    r = c.put(f"/api/files/{fid}", headers=SARA, files={"file": ("another-name.csv", V2)})
    assert r.status_code == 200 and r.json()["path"] == "uploads/sara/plan.csv"
    after = h.catalogue.entry(fid)
    assert rows(h, fid) == [["North", 1500], ["South", 300]] and after.version != before.version
    assert h.catalogue.parsed[fid].path == str(h.state_dir / "uploads" / "sara" / "plan.csv")
    assert (after.readers, after.data_class, after.owner) == (before.readers, "confidential", "sara")
    last = h.audit.tail(1)[0]
    assert last["kind"] == "file_ingested" and last["record"]["replaces"] == before.version
    again, _, _ = make_harness(deployment, [])
    assert rows(again, fid) == [["North", 1500], ["South", 300]] and again.catalogue.entry(fid).readers == after.readers


def test_a_replace_keeps_the_sharing_that_was_set_while_it_was_being_read(deployment, monkeypatch):
    c, h, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1, share_groups="finance").json()["file_id"]
    real, sara = catalogue_module.parse_file, h.settings.users["sara"]

    def parse_then_unshare(*a):
        pf = real(*a)
        monkeypatch.setattr(catalogue_module, "parse_file", real)
        h.set_file_access(sara, fid, [], "restricted")
        return pf

    monkeypatch.setattr(catalogue_module, "parse_file", parse_then_unshare)
    assert h.replace_file(sara, fid, V2)[1] is None
    e = h.catalogue.entry(fid)
    assert (e.readers, e.data_class) == (["sara"], "restricted") and len(rows(h, fid)) == 2


def test_a_file_deleted_while_its_replacement_is_read_stays_deleted(deployment, monkeypatch):
    c, h, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1).json()["file_id"]
    real, sara = catalogue_module.parse_file, h.settings.users["sara"]

    def parse_then_delete(*a):
        pf = real(*a)
        h.delete_file(sara, fid)
        return pf

    monkeypatch.setattr(catalogue_module, "parse_file", parse_then_delete)
    assert c.put(f"/api/files/{fid}", headers=SARA, files={"file": ("p.csv", V2)}).status_code == 404
    assert fid not in h.catalogue.entries and not list((h.state_dir / "uploads" / "sara").iterdir())


def test_delete_removes_the_file_its_rule_and_its_entry_for_good(deployment):
    c, h, _ = client(deployment)
    keep = put(c, SARA, "keep.csv", V1).json()["file_id"]
    fid = put(c, SARA, "gone.csv", V2, share_groups="finance").json()["file_id"]
    assert c.delete(f"/api/files/{fid}", headers=SARA).json() == {"deleted": "uploads/sara/gone.csv"}
    assert paths(c, SARA) == ["finance/sales.csv", "uploads/sara/keep.csv"]
    assert not (h.state_dir / "uploads" / "sara" / "gone.csv").exists()
    saved = json.loads((h.state_dir / "permissions.json").read_text())["items"]
    assert list(saved) == ["uploads/sara/keep.csv"]
    assert fid not in h.catalogue.parsed  # its content is not kept in memory either
    assert h.audit.tail(1)[0]["kind"] == "file_deleted"
    assert c.delete(f"/api/files/{fid}", headers=SARA).status_code == 404
    again, _, _ = make_harness(deployment, [])
    assert keep in again.catalogue.entries and fid not in again.catalogue.entries


def test_only_the_owner_or_an_admin_changes_an_upload_and_nobody_a_shipped_file(deployment):
    users = {"kim": ({"finance"}, False)}
    h, _, _ = make_harness(deployment, [])
    for uid, (groups, is_admin) in users.items():
        h.settings.users[uid] = User(uid, uid, groups, hash_token(f"{uid}-token"), admin=is_admin)
    c = TestClient(create_app(h))
    kim = {"Authorization": "Bearer kim-token"}
    shared = put(c, SARA, "shared.csv", V1, share_groups="finance").json()["file_id"]
    private = put(c, SARA, "private.csv", V1).json()["file_id"]
    shipped = next(f["file_id"] for f in c.get("/api/files", headers=SARA).json() if f["path"] == "finance/sales.csv")
    shipped_hr = next(f["file_id"] for f in c.get("/api/files", headers=OMAR).json() if f["path"] == "hr/salaries.csv")
    access = {"data_class": "public", "share_groups": []}
    for who, fid, status in (
        (kim, shared, 403),
        (kim, private, 404),
        (SARA, shipped, 403),
        (SARA, "f_nope", 404),
        (OMAR, shipped_hr, 403),
    ):
        assert c.delete(f"/api/files/{fid}", headers=who).status_code == status
        assert c.put(f"/api/files/{fid}", headers=who, files={"file": ("a.csv", V2)}).status_code == status
        assert c.patch(f"/api/files/{fid}", headers=who, json=access).status_code == status
    assert (deployment / "files" / "finance" / "sales.csv").exists()
    seen = {f["path"]: f for f in c.get("/api/files", headers=kim).json()}
    assert seen["uploads/sara/shared.csv"]["can_change"] is False
    assert "share_groups" not in seen["uploads/sara/shared.csv"]  # who it is shared with is the owner's business
    assert c.delete(f"/api/files/{private}", headers=OMAR).status_code == 200  # an admin can


@pytest.mark.parametrize(("groups", "sees"), [(["finance"], True), ([], False)])
def test_sharing_is_changed_after_the_upload_and_survives_a_restart(deployment, groups, sees):
    c, h, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1, share_groups="" if groups else "finance").json()["file_id"]
    r = c.patch(f"/api/files/{fid}", headers=SARA, json={"data_class": "confidential", "share_groups": groups})
    assert r.status_code == 200
    for x in (h, make_harness(deployment, [])[0]):
        assert x.catalogue.can_read(fid, "kim", {"finance"}) is sees
        assert x.catalogue.entry(fid).data_class == "confidential"
    mine = next(f for f in c.get("/api/files", headers=SARA).json() if f["file_id"] == fid)
    assert mine["can_change"] is True and mine["share_groups"] == groups


def test_sharing_with_a_group_you_are_not_in_is_refused_not_dropped(deployment):
    c, h, _ = client(deployment)
    r = put(c, SARA, "plan.csv", V1, share_groups="finance, hr")
    assert r.status_code == 400 and "hr" in r.json()["detail"] and "finance" not in r.json()["detail"]
    assert "uploads/sara/plan.csv" not in paths(c, SARA)
    fid = put(c, SARA, "plan.csv", V1).json()["file_id"]
    body = {"data_class": "internal", "share_groups": ["hr"]}
    assert c.patch(f"/api/files/{fid}", headers=SARA, json=body).status_code == 400
    assert c.patch(f"/api/files/{fid}", headers=SARA, json={**body, "data_class": "secret"}).status_code == 400
    assert h.catalogue.entry(fid).readers == ["sara"]
    h.settings.users["lee"] = User("lee", "Lee", {"legal"}, "0" * 64)
    body["share_groups"] = ["finance", "legal"]  # an admin may use any group the config's users have
    assert c.patch(f"/api/files/{fid}", headers=OMAR, json=body).status_code == 200
    assert h.catalogue.entry(fid).readers == ["sara", "group:finance", "group:legal"]


@pytest.mark.parametrize(
    ("name", "stored"),
    [
        ("..\\..\\evil.csv", "evil.csv"),
        ("../up.csv", "up.csv"),
        ("a b.csv", "a b.csv"),
        ("طلب.csv", "طلب.csv"),
        ("Shot 9.41\u202fPM.csv", "Shot 9.41\u202fPM.csv"),  # the space macOS writes in screenshot names
        ("\u200fطلب.csv", "\u200fطلب.csv"),
    ],
)
def test_a_file_name_is_only_ever_a_name(deployment, name, stored):
    h, _, _ = make_harness(deployment, [])
    entry, _ = h.upload(h.settings.users["sara"], name, V1, [], "internal")
    assert entry.path == f"uploads/sara/{stored}"


@pytest.mark.parametrize(
    "name",
    ["", ".hidden.csv", "bad\nname.csv", "a\x00.csv", "a\u202evsc.exe.csv", "a\u2028.csv", "x" * 201 + ".csv", ".."],
)
def test_a_bad_file_name_is_refused(deployment, name):
    h, _, _ = make_harness(deployment, [])
    with pytest.raises(ValueError, match="file name"):
        h.upload(h.settings.users["sara"], name, V1, [], "internal")


def test_a_size_cap_also_covers_a_replacement(deployment):
    c, h, _ = client(deployment, limits=Limits(max_upload_bytes=40))
    fid = put(c, SARA, "plan.csv", V1).json()["file_id"]
    assert c.put(f"/api/files/{fid}", headers=SARA, files={"file": ("p.csv", b"a\n" * 21)}).status_code == 413
    with pytest.raises(ValueError, match="larger than 40"):
        h.replace_file(h.settings.users["sara"], fid, b"a\n" * 21)
    assert rows(h, fid) == [["North", 1200]]


def test_what_a_crash_left_half_written_is_cleared_at_boot(deployment):
    c, h, _ = client(deployment)
    put(c, SARA, "plan.csv", V1)
    folder = h.state_dir / "uploads" / "sara"
    (folder / ".incoming-abc.csv").write_bytes(V2)
    make_harness(deployment, [])
    assert [p.name for p in folder.iterdir()] == ["plan.csv"]


def test_a_file_deleted_while_a_question_runs_is_gone_for_that_question(deployment):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, [], "internal")[0].file_id
    box = Sandbox(h.catalogue, "sara", sara.groups)
    h.delete_file(sara, fid)
    assert [f["path"] for f in box.list_files()] == ["finance/sales.csv"]
    assert [x["path"] for x in box.catalogue_query("region")] == ["finance/sales.csv"]
    with pytest.raises(SandboxError, match="no such file"):
        box.read_rows(fid)


def test_a_figure_from_a_file_deleted_before_the_answer_is_not_a_source(deployment):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, [], "internal")[0].file_id
    seen = {}

    def answer(messages):
        row = json.loads(messages[-1].content)["rows"][0]
        seen["pointer"] = row["revenue"]["pointer"]
        h.delete_file(sara, fid)
        return f"Revenue is 1,200 [[src:{seen['pointer']}]]."

    h.router.adapters["cloud"].script = [SCOPE_OK, [("read_rows", {"file_id": fid})], answer]
    r = h.ask(sara, "What is the revenue?", "c1")
    assert "1,200" not in r.answer and [x["figure"] for x in r.removed] == ["1,200"] and r.sources == []


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_large_file_being_read_does_not_stop_other_requests(deployment, monkeypatch, method):
    c, _, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1).json()["file_id"]
    url = "/api/files" if method == "POST" else f"/api/files/{fid}"
    real, reading, release = catalogue_module.parse_file, threading.Event(), threading.Event()

    def slow(*a):
        reading.set()
        assert release.wait(6)
        return real(*a)

    monkeypatch.setattr(catalogue_module, "parse_file", slow)
    out = {}
    with c:  # one event loop for every request, as in the running server
        t = threading.Thread(
            target=lambda: out.update(r=c.request(method, url, headers=SARA, files={"file": ("plan.csv", V2)}))
        )
        t.start()
        assert reading.wait(5)
        done = {}
        probe = threading.Thread(
            target=lambda: done.update(h=c.get("/api/health"), f=c.get("/api/files", headers=SARA))
        )
        probe.start()
        probe.join(3)
        release.set()
        t.join(10)
    assert "f" in done, "the server answered nobody while it read the file"
    assert done["h"].status_code == 200 and done["f"].status_code == 200
    assert out["r"].status_code == 200


def test_a_scanned_pdf_says_so_when_uploaded(deployment):
    from .pdfmaker import make_pdf

    c, _, _ = client(deployment)
    r = put(c, SARA, "scan.pdf", make_pdf([""]))
    assert r.status_code == 200 and "no text layer" in r.json()["warnings"][0]


@pytest.mark.parametrize("name", ["plan.csv", "other.csv"])
def test_uploading_again_gives_a_file_that_lost_its_rule_its_owner_back(deployment, name):
    h, _, _ = make_harness(deployment, [])
    (h.uploads_dir / "sara").mkdir(parents=True)
    (h.uploads_dir / "sara" / name).write_bytes(V1)  # stored, but its rule never saved: admins only
    h, _, _ = make_harness(deployment, [])
    assert h.catalogue.unmatched == {f"uploads/sara/{name}"}
    entry, _ = h.upload(h.settings.users["sara"], name, V2, [], "internal")
    assert h.catalogue.unmatched == set() and entry.owner == "sara"


@pytest.mark.parametrize(
    ("data", "warns"),
    [
        ("name,amount\nCafé,5\n".encode("cp1252"), True),
        ("name,amount\nCafé,5\n".encode("utf-16"), False),
        ("name,amount\nCafé,5\n".encode("utf-8-sig"), False),
    ],
)
def test_text_saved_by_other_programs_is_read_as_written(deployment, data, warns):
    c, h, _ = client(deployment)
    r = put(c, SARA, "plan.csv", data).json()
    assert rows(h, r["file_id"]) == [["Café", 5]] and h.catalogue.parsed[r["file_id"]].tables[0].columns[0] == "name"
    assert bool(r["warnings"]) is warns and all("Windows-1252" in w for w in r["warnings"])


@pytest.mark.parametrize("groups", [[], ["finance"]])
def test_sharing_changed_at_the_moment_of_a_replace_is_never_undone(deployment, monkeypatch, groups):
    c, h, _ = client(deployment)
    fid = put(c, SARA, "plan.csv", V1, share_groups="" if groups else "finance").json()["file_id"]
    sara, real, changes = h.settings.users["sara"], catalogue_module.os.replace, []

    def replace_while_sharing_changes(a, b):
        if not changes and str(b).endswith("plan.csv"):
            changes.append(threading.Thread(target=lambda: h.set_file_access(sara, fid, groups, "confidential")))
            changes[0].start()
            changes[0].join(0.3)
        real(a, b)

    monkeypatch.setattr(catalogue_module.os, "replace", replace_while_sharing_changes)
    assert h.replace_file(sara, fid, V2)[1] is None
    changes[0].join(5)
    e = h.catalogue.entry(fid)
    assert e.readers == ["sara", *(f"group:{g}" for g in groups)] and e.data_class == "confidential"
    assert make_harness(deployment, [])[0].catalogue.entry(fid).readers == e.readers


def test_nobody_sees_a_file_halfway_through_a_replace(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    first = h.upload(sara, "plan.csv", V1, [], "internal")[0]
    real, seen, readers = catalogue_module.os.replace, [], []

    def replace_while_read(a, b):
        real(a, b)
        if str(b).endswith("plan.csv"):
            readers.append(threading.Thread(target=lambda: seen.append(h.catalogue.entry(first.file_id).version)))
            readers[0].start()
            readers[0].join(0.3)
            assert seen == []

    monkeypatch.setattr(catalogue_module.os, "replace", replace_while_read)
    second = h.upload(sara, "plan.csv", V2, [], "internal")[0]
    readers[0].join(5)
    assert seen == [second.version] != [first.version]


class DiskFull(OSError):
    pass


def _fail_saves(monkeypatch, h, after):
    """Let `after` saves of the state through, then fail, as a full disk does."""
    real, seen = h.save_state, []

    def save():
        seen.append(1)
        if len(seen) > after:
            raise DiskFull("no space left on device")
        real()

    monkeypatch.setattr(h, "save_state", save)


@pytest.mark.parametrize(
    ("old", "new", "finance_reads"),
    [(["finance"], [], False), ([], ["finance"], False), (["finance"], ["finance"], True)],
)
def test_new_content_is_never_left_under_a_wider_rule_when_the_save_fails(
    deployment, monkeypatch, old, new, finance_reads
):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, old, "internal")[0].file_id
    _fail_saves(monkeypatch, h, after=1 if old != new else 0)
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, new, "internal")
    after = make_harness(deployment, [])[0]
    assert rows(after, fid) == [["North", 1500], ["South", 300]]
    assert after.catalogue.can_read(fid, "kim", {"finance"}) is finance_reads
    assert after.catalogue.can_read(fid, "sara", set())


def test_when_the_narrower_rule_cannot_be_saved_nothing_is_replaced(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id
    _fail_saves(monkeypatch, h, after=0)
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, [], "restricted")
    for x in (h, make_harness(deployment, [])[0]):
        assert rows(x, fid) == [["North", 1200]]
        assert (x.catalogue.entry(fid).readers, x.catalogue.entry(fid).data_class) == (
            ["sara", "group:finance"],
            "internal",
        )


def test_when_the_new_file_cannot_be_put_in_place_the_old_access_comes_back(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id

    def refuse(*a):
        raise DiskFull("cannot rename")

    monkeypatch.setattr(h.catalogue, "place", refuse)
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, [], "restricted")
    for x in (h, make_harness(deployment, [])[0]):
        assert rows(x, fid) == [["North", 1200]] and x.catalogue.entry(fid).readers == ["sara", "group:finance"]


def test_the_rules_are_saved_from_a_copy(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    seen = []
    monkeypatch.setattr("kharness.harness.write_state", lambda path, kind, items: seen.append((kind, items)))
    h.save_state()
    saved = dict(seen)["permissions"]
    assert saved == h.manifest.overlay and saved is not h.manifest.overlay


def test_an_admin_can_replace_share_and_delete_a_file_whose_rule_was_lost(deployment):
    h, _, _ = make_harness(deployment, [])
    (h.uploads_dir / "sara").mkdir(parents=True)
    for name in ("a.csv", "b.csv", "c.csv"):
        (h.uploads_dir / "sara" / name).write_bytes(V1)
    c, h, _ = client(deployment)
    a, b = (h.catalogue.file_id_for(f"uploads/sara/{n}.csv") for n in "ab")
    assert c.put(f"/api/files/{a}", headers=OMAR, files={"file": ("a.csv", V2)}).status_code == 200
    assert len(rows(h, a)) == 2 and "uploads/sara/a.csv" in h.catalogue.unmatched  # still admins only
    body = {"data_class": "internal", "share_groups": ["finance"]}
    assert c.patch(f"/api/files/{a}", headers=OMAR, json=body).status_code == 200
    assert h.catalogue.can_read(a, "sara", {"finance"})
    assert c.delete(f"/api/files/{b}", headers=OMAR).status_code == 200
    assert h.catalogue.unmatched == {"uploads/sara/c.csv"}
    put(c, SARA, "c.csv", V2)  # her own upload gives the file a rule again
    assert h.catalogue.unmatched == set() and h.catalogue.can_read(
        h.catalogue.file_id_for("uploads/sara/c.csv"), "sara", set()
    )


def test_replacing_a_file_counts_towards_the_rate_limit(deployment):
    c, _, _ = client(deployment, limits=Limits(rate_limit_per_minute=2))
    fid = put(c, SARA, "plan.csv", V1).json()["file_id"]
    codes = [c.put(f"/api/files/{fid}", headers=SARA, files={"file": ("p.csv", V2)}).status_code for _ in range(2)]
    assert codes == [200, 429]


@pytest.mark.parametrize("data_class", ["confidential", "restricted"])
def test_a_catalogue_hit_brings_its_data_class_into_the_question(deployment, data_class):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    h.upload(sara, "zebra.csv", b"zebra,amount\nx,1\n", [], data_class)
    box = Sandbox(h.catalogue, "sara", sara.groups)
    box.catalogue_query("zebra")
    assert data_class in box.data_classes


def test_a_failed_replace_does_not_undo_sharing_changed_meanwhile(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara, changes = h.settings.users["sara"], []
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id

    def refuse(*a):
        changes.append(threading.Thread(target=lambda: h.set_file_access(sara, fid, [], "restricted")))
        changes[0].start()
        changes[0].join(0.3)
        raise DiskFull("cannot rename")

    monkeypatch.setattr(h.catalogue, "place", refuse)
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, [], "confidential")
    changes[0].join(5)
    e = h.catalogue.entry(fid)
    assert (e.readers, e.data_class) == (["sara"], "restricted")
