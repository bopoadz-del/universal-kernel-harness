"""Uploaded files: a file that cannot be read never replaces a good one; owners replace, share and delete their own."""

import base64
import io
import json
import threading
import zlib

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


def _book(*cells):
    wb = openpyxl.Workbook()
    if cells:
        wb.active.append(list(cells))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


EMPTY_BOOK, BLANK_BOOK = _book(), _book(" ", "  ")
ASCII_PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n\ntrailer << /Root 1 0 R >>\n%%EOF\n"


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
        ("note.md", b"Pay 1,200 by May", b"\xe2\xe3\x02\x13 compressed \x04", None),
        # other kinds of file whose bytes are all ordinary characters
        ("note.txt", b"Pay 1,200 by May", ASCII_PDF, None),
        ("note.md", b"Pay 1,200 by May", b"junk before it\r" + ASCII_PDF.replace(b"\n", b"\r"), None),
        ("plan.csv", V1, ASCII_PDF, [["North", 1200]]),
        ("plan.tsv", b"a\tb\n1\t2\n", b"\xef\xbb\xbf" + ASCII_PDF, [[1, 2]]),
        ("note.txt", b"Pay 1,200 by May", b"{\\rtf1\\ansi Pay 9,900 by June}", None),
        ("note.txt", b"Pay 1,200 by May", b"%!PS-Adobe-3.0\n(9,900) show\n", None),
        ("plan.csv", V1, b"<!DOCTYPE html>\n<html><body>Please sign in</body></html>", [["North", 1200]]),
        ("plan.csv", V1, b'<?xml version="1.0"?>\n<Workbook></Workbook>', [["North", 1200]]),
        ("plan.csv", V1, b"<!-- error page -->\n<table><tr><td>Sign in</td></tr></table>", [["North", 1200]]),
        ("plan.csv", V1, b"<table>\n<tr><td>9</td></tr></table>", [["North", 1200]]),
        ("plan.csv", V1, b"<div>" + b"Please sign in. " * 100 + b"</div>", [["North", 1200]]),
        ("plan.csv", V1, b"<Workbook xmlns='u'>\n\t<Row/>\n</Workbook>", [["North", 1200]]),
        ("plan.csv", V1, b"<style>\r\n\tb {}\r\n</style>", [["North", 1200]]),
        # cut short, so nothing in them is closed
        ("plan.csv", V1, b"\n<html>\n\t<head>\n", [["North", 1200]]),
        ("plan.csv", V1, b"<head>\n\t<title>", [["North", 1200]]),
        ("plan.csv", V1, b"<body>\n\tPlease sign in", [["North", 1200]]),
        ("plan.csv", V1, b"<table>\n\t<tr>", [["North", 1200]]),
        ("plan.tsv", b"a\tb\n1\t2\n", b"<table>\n\t<tr>\n\t\t<td>9</td></tr>", [[1, 2]]),
        ("plan.csv", V1, b"<!-- " + b"licence " * 200 + b"-->\n<table>", [["North", 1200]]),
        # a quoted cell that never closes swallows every row after it
        ("plan.csv", V1, b'region,revenue\n"North,1500\nSouth,300\nEast,7\n', [["North", 1200]]),
        # nothing in it, at any depth
        ("plan.json", b'[{"a": 7}]', b"[{}]", [[7]]),
        ("plan.json", b'[{"a": 7}]', b'[[], [null, " "]]', [[7]]),
        ("plan.xlsx", xlsx(4500), BLANK_BOOK, [["steel", 4500]]),
        # text that can only be read in part
        ("plan.csv", V1, "name,amount\nStück,9\n".encode("cp850"), [["North", 1200]]),
        ("note.txt", b"Pay 1,200 by May", "Café “900” ".encode() + b"caf\xe9", None),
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
    last = h.audit.tail(1)[0]
    assert last["kind"] == "file_access_changed" and last["record"]["data_class"] == "confidential"
    assert last["record"]["before"]["readers"] == (["sara"] if groups else ["sara", "group:finance"])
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


@pytest.mark.parametrize("gone", ["plan.csv", "note.txt"])
def test_a_search_of_every_file_goes_on_without_one_that_was_deleted(deployment, gone):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    ids = {
        n: h.upload(sara, n, d, [], "internal")[0].file_id
        for n, d in (("plan.csv", b"region,x\nNorthern,1\n"), ("note.txt", b"Northern office"))
    }
    box = Sandbox(h.catalogue, "sara", sara.groups)
    before = {x["file_id"] for x in box.grep("North")}
    assert before >= set(ids.values()) and len(before) == 3
    h.delete_file(sara, ids[gone])
    assert {x["file_id"] for x in box.grep("North")} == before - {ids[gone]}
    with pytest.raises(SandboxError, match="no such file"):  # asked for by name, it is an error
        box.grep("North", [ids[gone]])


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


def _pdf(*streams, names=("/FlateDecode",)):
    """A PDF with one page for each stream of page content, stored exactly as given."""
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, EncodedStreamObject, NameObject

    from .pdfmaker import make_pdf

    writer = PdfWriter(clone_from=io.BytesIO(make_pdf(["x"] * len(streams))))
    for page, data in zip(writer.pages, streams, strict=True):
        content = EncodedStreamObject()
        content._data = data
        content[NameObject("/Filter")] = ArrayObject(NameObject(n) for n in names)
        page[NameObject("/Contents")] = writer._add_object(content)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _drawn(total):
    lines = "".join(f"(Item {i} costs {i * 37 % 1000}) Tj T* " for i in range(60))
    return zlib.compress(f"BT /F1 12 Tf 72 720 Td {lines}(TOTAL {total}) Tj ET".encode())


def _flip(data, at):
    return data[:at] + bytes([data[at] ^ 0x40]) + data[at + 1 :]


GOOD_PDF = _pdf(_drawn(100), _drawn(200))


@pytest.mark.parametrize("at", [0, 1, 40, 150, 300, -5, -1])
@pytest.mark.parametrize("wrapped", [False, True])
def test_a_pdf_with_a_damaged_page_never_replaces_the_good_one(deployment, at, wrapped):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "d.pdf", GOOD_PDF, [], "internal")[0].file_id
    before = content(h, fid)
    names = ("/ASCII85Decode", "/FlateDecode") if wrapped else ("/FlateDecode",)

    def page(data):
        return base64.a85encode(data) + b"~>" if wrapped else data

    entry, why = h.upload(
        sara, "d.pdf", _pdf(page(_drawn(300)), page(_flip(_drawn(400), at)), names=names), [], "internal"
    )
    assert entry is None and "the PDF is damaged" in why and content(h, fid) == before
    assert h.upload(sara, "d.pdf", _pdf(page(_drawn(300)), page(_drawn(400)), names=names), [], "internal")[0]
    text = " ".join(p.text for p in h.catalogue.parsed[fid].paragraphs)
    assert "TOTAL 300" in text and "TOTAL 400" in text and "TOTAL 100" not in text


def _pdf_in_its_own_font(names_most=True, rest=""):
    """A PDF as office programs write them: glyph numbers for text, and a table in the font that names each glyph."""
    letters = dict(enumerate("Item costs 0123456789", start=1))
    text = "Item costs 1234"
    glyphs = "".join(f"{next(n for n, c in letters.items() if c == t):04X}" for t in text)
    named = letters if names_most else {n: c if c in "Ie " else rest for n, c in letters.items() if rest or c in "Ie "}
    rows = "\n".join(f"<{n:04X}> <{ord(c):04X}>" for n, c in named.items())
    table = (
        "/CIDInit /ProcSet findresource begin begincmap 1 begincodespacerange <0000> <FFFF> endcodespacerange\n"
        f"{len(named)} beginbfchar\n{rows}\nendbfchar endcmap end"
    )
    page = f"BT /F1 12 Tf 72 720 Td <{glyphs}> Tj ET"
    bodies = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font 5 0 R >> >>",
        f"<< /Length {len(page)} >>\nstream\n{page}\nendstream",
        "<< /F1 6 0 R >>",
        "<< /Type /Font /Subtype /Type0 /BaseFont /A /Encoding /Identity-H /DescendantFonts [7 0 R] /ToUnicode 8 0 R >>",
        "<< /Type /Font /Subtype /CIDFontType2 /BaseFont /A /DW 600 "
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> >>",
        f"<< /Length {len(table)} >>\nstream\n{table}\nendstream",
    ]
    out, offsets = b"%PDF-1.5\n", []
    for n, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += b"xref\n0 9\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer\n<< /Size 9 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref


@pytest.mark.parametrize("lost", [5, 6, 8])  # the page's list of fonts, the font, and the table that names its glyphs
def test_a_pdf_that_lost_a_font_never_replaces_the_good_one(deployment, lost):
    h, _, _ = make_harness(deployment, [])
    sara, good = h.settings.users["sara"], _pdf_in_its_own_font()
    fid = h.upload(sara, "d.pdf", good, [], "internal")[0].file_id
    before = content(h, fid)
    assert before[2] == ["Item costs 1234"] and h.catalogue.entry(fid).warnings == []
    at = good.index(b"%d 0 obj" % lost)
    bad = good[:at] + b"\0" * 16 + good[at + 16 :]
    entry, why = h.upload(sara, "d.pdf", bad, [], "internal")
    assert entry is None and "a font of page 1 cannot be found" in why and content(h, fid) == before
    (h.uploads_dir / "sara" / "d.pdf").write_bytes(bad)  # one stored by an earlier release stays listed
    assert fid in make_harness(deployment, [])[0].catalogue.entries


@pytest.mark.parametrize("rest", ["", "\ufffd"], ids=["not named", "named unknown"])
def test_a_pdf_whose_font_names_few_of_its_characters_is_refused_when_new_and_warned_about_when_stored(
    deployment, rest
):
    h, _, _ = make_harness(deployment, [])
    few = _pdf_in_its_own_font(names_most=False, rest=rest)
    sara, good = h.settings.users["sara"], _pdf_in_its_own_font()
    fid = h.upload(sara, "d.pdf", good, [], "internal")[0].file_id
    entry, why = h.upload(sara, "d.pdf", few, [], "internal")
    assert entry is None and "most of the text of page 1 cannot be read" in why
    (h.uploads_dir / "sara" / "d.pdf").write_bytes(few)
    warnings = make_harness(deployment, [])[0].catalogue.entry(fid).warnings
    assert warnings == ["some characters on page(s) 1 could not be read"]


def test_a_damaged_picture_in_a_pdf_does_not_stop_its_text_from_being_read(deployment):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import EncodedStreamObject, NameObject

    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    for kind, fine in (("/Image", True), ("/Form", False)):  # a form holds text, so a damaged one is refused
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(GOOD_PDF)))
        part = EncodedStreamObject()
        part._data = _drawn(300)[:-60]
        part[NameObject("/Subtype")], part[NameObject("/Filter")] = NameObject(kind), NameObject("/FlateDecode")
        writer.pages[0][NameObject("/PieceInfo")] = writer._add_object(part)
        buf = io.BytesIO()
        writer.write(buf)
        entry, why = h.upload(sara, "d.pdf", buf.getvalue(), [], "internal")
        assert (entry is not None) is fine and (fine or "the PDF is damaged" in why)


@pytest.mark.parametrize(
    ("data", "fine"),
    [
        (_drawn(300) + b"\r\n", True),  # some programs add a line end
        (_drawn(300)[:-4], True),  # or leave the checksum out
        (_drawn(300)[:-3] + b"\r", True),
        (_drawn(300)[:-60], False),  # cut off
        (b"", True),  # a page with nothing on it
    ],
)
def test_what_pdf_readers_allow_at_the_end_of_a_page_is_allowed(deployment, data, fine):
    h, _, _ = make_harness(deployment, [])
    entry, _ = h.upload(h.settings.users["sara"], "d.pdf", _pdf(_drawn(100), data), [], "internal")
    assert (entry is not None) is fine


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        (b"/Count 2", b"/Count 3", "1 of its 3 pages cannot be found"),
        (b"/MediaBox [ 0 0 612", b"/MediaBox S 0 0 612", "page 1 cannot be read"),
        (b"/Contents ", b"/Contents 9", "the content of page 1 cannot be found"),
    ],
)
def test_a_pdf_that_lost_a_page_is_refused_when_new_and_kept_when_stored(deployment, old, new, why):
    assert old in GOOD_PDF
    bad = GOOD_PDF.replace(old, new, 1)
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "d.pdf", GOOD_PDF, [], "internal")[0].file_id
    entry, reason = h.upload(sara, "d.pdf", bad, [], "internal")
    assert entry is None and "the PDF is damaged" in reason and why in reason
    (h.uploads_dir / "sara" / "d.pdf").write_bytes(bad)
    assert fid in make_harness(deployment, [])[0].catalogue.entries


def _two_sheets(first, second):
    wb = openpyxl.Workbook()
    for ws, value in ((wb.active, first), (wb.create_sheet("Two"), second)):
        ws.append(["amount"])
        ws.append([value])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest.mark.parametrize("sheet", [b"sheet1", b"sheet2"])
def test_a_workbook_that_lost_a_sheet_is_refused_when_new_and_kept_when_stored(deployment, sheet):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "d.xlsx", _two_sheets(1, 2), [], "internal")[0].file_id
    before, new = content(h, fid), _two_sheets(3, 4)
    at = new.rindex(b"xl/worksheets/" + sheet)  # its name in the archive's list, which no checksum covers
    entry, why = h.upload(sara, "d.xlsx", _flip(new, at + 15), [], "internal")
    assert entry is None and "the workbook is damaged" in why and content(h, fid) == before
    (h.uploads_dir / "sara" / "d.xlsx").write_bytes(_flip(new, at + 15))
    assert len(make_harness(deployment, [])[0].catalogue.parsed[fid].tables) == 1


def test_a_pdf_that_unpacks_past_the_cap_is_refused(deployment):
    h, _, _ = make_harness(deployment, [], limits=Limits(max_unzipped_bytes=3000))
    sara = h.settings.users["sara"]
    assert h.upload(sara, "a.pdf", _pdf(_drawn(1)), [], "internal")[0]
    assert "size cap" in h.upload(sara, "b.pdf", _pdf(_drawn(1), _drawn(2)), [], "internal")[1]


@pytest.mark.parametrize("name", ["plan.csv", "other.csv"])
def test_uploading_again_gives_a_file_that_lost_its_rule_its_owner_back(deployment, name):
    h, _, _ = make_harness(deployment, [])
    (h.uploads_dir / "sara").mkdir(parents=True)
    (h.uploads_dir / "sara" / name).write_bytes(V1)  # stored, but its rule never saved: admins only
    h, _, _ = make_harness(deployment, [])
    assert h.catalogue.unmatched == {f"uploads/sara/{name}"}
    entry, _ = h.upload(h.settings.users["sara"], name, V2, [], "internal")
    assert h.catalogue.unmatched == set() and entry.owner == "sara"


def test_a_file_that_lost_its_rule_is_not_opened_before_its_new_content_is_in_place(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    (h.uploads_dir / "sara").mkdir(parents=True)
    (h.uploads_dir / "sara" / "plan.csv").write_bytes(V1)  # admins only
    h, _, _ = make_harness(deployment, [])
    real, saved = h.catalogue.place, []

    def place(*a):
        saved.append(json.loads((h.state_dir / "permissions.json").read_text())["items"])
        return real(*a)

    monkeypatch.setattr(h.catalogue, "place", place)
    entry, _ = h.upload(h.settings.users["sara"], "plan.csv", V2, ["finance"], "internal")
    assert saved == [{}] and entry.readers == ["sara", "group:finance"]
    assert make_harness(deployment, [])[0].catalogue.entry(entry.file_id).readers == entry.readers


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


@pytest.mark.parametrize("end", ["\r", "\r\n", "\n"])
def test_every_kind_of_line_end_is_read_the_same(deployment, end):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    table = f'item,amount{end}"steel{end}bar",4500{end}sand,300{end}'.encode()
    fid = h.upload(sara, "plan.csv", table, [], "internal")[0].file_id
    assert rows(h, fid) == [["steel\nbar", 4500], ["sand", 300]]
    text = f"Rent is 900,{end}paid monthly.{end}{end}Term is 5 years.{end}".encode()
    fid = h.upload(sara, "lease.txt", text, [], "internal")[0].file_id
    assert [p.text for p in h.catalogue.parsed[fid].paragraphs] == ["Rent is 900,\npaid monthly.", "Term is 5 years."]
    assert h.catalogue.parsed[fid].paragraphs[1].pointer.endswith(":p:28-45#2")


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("note.txt", b"A PDF opens with %PDF-1.7 and an RTF file with {\\rtf1."),
        ("page.md", b"<html> is the first tag of a web page."),
        ("log.txt", b"\x1b[32mpassed\x1b[0m"),
        ("fields.csv", b"<name>,<amount>\nsteel,</b>\n"),
        ("fields.tsv", b"<name>\t<amount>\nsteel\t</b>\n"),
        ("semi.csv", b"<name>;<amount>\nsteel;</b>\n"),
        ("spaced.csv", b"<name> ,<amount>\nsteel,</b>\n"),
        ("one.csv", b"<name>\nsteel\nsand\n"),
        ("limits.csv", b"<LOQ,12\n>ULOQ,900\n<5,3\n"),
        ("pipes.csv", b'size,count\n5" pipe,2\n"6"" pipe",3\n'),
        ("note.txt", b'She said "yes'),
        ("tags.csv", b"tag,use\n<html>,page\nthe %PDF-1.7 mark,header\n"),
    ],
)
def test_text_about_other_kinds_of_file_is_still_text(deployment, name, data):
    h, _, _ = make_harness(deployment, [])
    entry, failure = h.upload(h.settings.users["sara"], name, data, [], "internal")
    assert failure is None and entry.warnings == []


@pytest.mark.parametrize(
    ("name", "data", "reads", "warns"),
    [
        ("mac.csv", b"item,amount\rsteel,4500\r", [["steel", 4500]], ""),
        ("dos.csv", "Stück,Preis\nGröße,900\n".encode("cp850"), None, "could not be read"),
        ("one-bad-byte.txt", "Café “900” ".encode() + b"caf\xe9", ["Café “900” caf\ufffd"], "could not be read"),
        ("mostly-utf8.txt", "Café à é ".encode() + b"\xe9", ["Café à é \ufffd"], "could not be read"),
        ("west.txt", "Café à 900".encode("cp1252"), ["Café à 900"], "Windows-1252"),
        ("no-mark.csv", "a,b\n1,2\n".encode("utf-16-le"), None, ""),
        ("cut.txt", "Rent 900".encode("utf-16") + b"x", ["Rent 900\ufffd"], "could not be read"),
        ("picture.md", b"\x89PNG\0\0", None, ""),
        ("really-a-pdf.txt", ASCII_PDF, None, ""),
        ("blank.txt", b" \n\n ", [], ""),
        ("blank.csv", b"\n , \n", None, ""),
        ("blank.json", b"[]", ["[]"], ""),
        ("blank.xlsx", EMPTY_BOOK, [], ""),
        ("open-quote.csv", b'a,b\n"1,2\n3,4\n', [["1,2\n3,4\n", None]], ""),
        ("deep.json", b"[" * 700 + b"1" + b"]" * 700, None, ""),
    ],
)
def test_a_file_stored_by_an_earlier_release_stays_listed(deployment, name, data, reads, warns):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, name, xlsx(1) if name.endswith("xlsx") else b"[1]", ["finance"], "internal")[0].file_id
    (h.uploads_dir / "sara" / name).write_bytes(data)
    h, _, _ = make_harness(deployment, [])
    entry, pf = h.catalogue.entry(fid), h.catalogue.parsed[fid]
    assert entry.readers == ["sara", "group:finance"] and h.catalogue.failure_list() == {}
    if reads is not None:
        got = [[c.value for c in r] for t in pf.tables for r in t.rows] or [p.text for p in pf.paragraphs]
        assert got == reads
    assert warns in " ".join(entry.warnings) and (not warns or len(entry.warnings) == 1)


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
    """Let `after` saves of the access rules through, then fail, as a full disk does."""
    real, seen = h._save_permissions, []

    def save():
        seen.append(1)
        if len(seen) > after:
            raise DiskFull("no space left on device")
        real()

    monkeypatch.setattr(h, "_save_permissions", save)


@pytest.mark.parametrize(("old", "new"), [(["finance"], []), ([], ["finance"])])
def test_new_content_is_never_left_under_a_wider_rule_when_the_save_fails(deployment, monkeypatch, old, new):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, old, "internal")[0].file_id
    _fail_saves(monkeypatch, h, after=1)
    if new:  # wider than before: a second save widens the rule once the new content is in place
        with pytest.raises(DiskFull):
            h.upload(sara, "plan.csv", V2, new, "internal")
    else:  # narrower: the one save before the content changes is all it takes
        h.upload(sara, "plan.csv", V2, new, "internal")
    for x in (h, make_harness(deployment, [])[0]):  # what is listed now is what is listed after a restart
        assert rows(x, fid) == [["North", 1500], ["South", 300]]
        assert x.catalogue.entry(fid).readers == ["sara"]


def test_a_replace_under_the_same_rule_needs_one_save(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id
    _fail_saves(monkeypatch, h, after=1)
    assert h.upload(sara, "plan.csv", V2, ["finance"], "internal")[0]
    assert rows(h, fid) == [["North", 1500], ["South", 300]] and h.catalogue.can_read(fid, "kim", {"finance"})


def test_a_replace_whose_rule_cannot_be_saved_changes_nothing(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id
    _fail_saves(monkeypatch, h, after=0)
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, ["finance"], "internal")
    with pytest.raises(DiskFull):
        h.replace_file(sara, fid, V2)
    with pytest.raises(DiskFull):
        h.upload(sara, "new.csv", V2, [], "internal")
    for x in (h, make_harness(deployment, [])[0]):
        assert rows(x, fid) == [["North", 1200]] and x.catalogue.can_read(fid, "kim", {"finance"})
        assert [e.path for e in x.catalogue.snapshot() if e.owner == "sara"] == ["uploads/sara/plan.csv"]


def _unlisted(h, sara, fid, monkeypatch):
    (h.uploads_dir / "sara" / "plan.csv").write_bytes(b"")  # damaged on disk: not listed after the restart


def _failed_delete(h, sara, fid, monkeypatch):
    with monkeypatch.context() as m:
        _fail_saves(m, h, after=0)
        with pytest.raises(DiskFull):
            h.delete_file(sara, fid)


def _failed_unshare(h, sara, fid, monkeypatch):
    with monkeypatch.context() as m:
        _fail_saves(m, h, after=0)
        with pytest.raises(DiskFull):
            h.set_file_access(sara, fid, [], "restricted")


@pytest.mark.parametrize("earlier", [_unlisted, _failed_delete, _failed_unshare])
@pytest.mark.parametrize("saves", [0, 1])
def test_a_rule_left_from_before_never_opens_new_content(deployment, monkeypatch, earlier, saves):
    h, _, _ = make_harness(deployment, [])
    fid = h.upload(h.settings.users["sara"], "plan.csv", V1, ["finance"], "internal")[0].file_id
    earlier(h, h.settings.users["sara"], fid, monkeypatch)
    if earlier is _unlisted:
        h, _, _ = make_harness(deployment, [])
        assert fid not in h.catalogue.entries
    _fail_saves(monkeypatch, h, after=saves)
    try:
        h.upload(h.settings.users["sara"], "plan.csv", V2, [], "restricted")
    except DiskFull:
        assert saves == 0
    after = make_harness(deployment, [])[0]
    new = fid in after.catalogue.entries and len(rows(after, fid)) == 2
    assert new is (saves == 1)
    if new:
        e = after.catalogue.entry(fid)
        assert (e.readers, e.data_class) == (["sara"], "restricted")


@pytest.mark.parametrize("change", [_failed_delete, _failed_unshare])
def test_a_delete_or_a_new_access_that_cannot_be_saved_changes_nothing(deployment, monkeypatch, change):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id
    change(h, sara, fid, monkeypatch)
    for x in (h, make_harness(deployment, [])[0]):
        e = x.catalogue.entry(fid)
        assert rows(x, fid) == [["North", 1200]]
        assert (e.readers, e.data_class) == (["sara", "group:finance"], "internal")
    assert h.delete_file(sara, fid).path == "uploads/sara/plan.csv"  # and it works once there is space


def test_a_file_that_cannot_be_removed_keeps_its_rule(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, ["finance"], "internal")[0].file_id

    def refuse(*a):
        raise DiskFull("read-only")

    monkeypatch.setattr(h.catalogue, "remove", refuse)
    with pytest.raises(DiskFull):
        h.delete_file(sara, fid)
    for x in (h, make_harness(deployment, [])[0]):
        assert x.catalogue.entry(fid).readers == ["sara", "group:finance"]


@pytest.mark.parametrize(("old", "new"), [(["finance"], []), ([], ["finance"])])
def test_a_stop_right_after_the_content_changed_leaves_the_narrower_rule(deployment, monkeypatch, old, new):
    h, _, _ = make_harness(deployment, [])
    sara = h.settings.users["sara"]
    fid = h.upload(sara, "plan.csv", V1, old, "internal")[0].file_id

    def stop(folder):
        raise DiskFull("the disk is gone")

    monkeypatch.setattr(catalogue_module, "_sync_folder", stop)  # runs just after the file took its place
    with pytest.raises(DiskFull):
        h.upload(sara, "plan.csv", V2, new, "internal")
    for x in (h, make_harness(deployment, [])[0]):
        assert len(rows(x, fid)) == 2 and x.catalogue.entry(fid).readers == ["sara"]


def test_a_delete_waits_for_a_replace_that_is_under_way(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    sara, real, deletes = h.settings.users["sara"], h.catalogue.place, []
    fid = h.upload(sara, "plan.csv", V1, [], "internal")[0].file_id

    def place_while_deleting(*a):
        deletes.append(threading.Thread(target=lambda: h.delete_file(sara, fid)))
        deletes[0].start()
        deletes[0].join(0.3)
        return real(*a)

    monkeypatch.setattr(h.catalogue, "place", place_while_deleting)
    assert h.replace_file(sara, fid, V2)[1] is None
    deletes[0].join(5)
    assert fid not in h.catalogue.entries and h.manifest.overlay == {}
    assert not (h.uploads_dir / "sara" / "plan.csv").exists()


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
