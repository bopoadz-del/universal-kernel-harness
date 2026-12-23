"""Starting an empty company, and bringing a deployment's state back from a backup."""

import errno
import fcntl
import gzip
import io
import json
import os
import shutil
import tarfile
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest

from kharness import cli
from kharness.audit import AuditLog
from kharness.backup import (
    ANCHOR,
    BLOCK,
    LOG,
    MANIFEST,
    STAGE,
    BackupError,
    _full_lines,
    _paths,
    restore_backup,
    write_backup,
)
from kharness.company import TEMPLATE, start_company
from kharness.config import ConfigError, read_config
from kharness.harness import load_config
from kharness.state import LOCK, StateError, state_lock

from .test_api import OMAR, SARA, client
from .test_cli import ROOT, run_cli
from .test_people import URL, add, me
from .test_thinking_providers import SCOPE


@pytest.fixture
def own_state(monkeypatch):
    """The state directory comes from the config, as it does for a new company."""
    monkeypatch.delenv("KHARNESS_STATE_DIR")


# ---------- a new company ----------
@pytest.mark.parametrize(("name", "admin"), [("First & Co", "admin"), ("شركة", "boss.1")])
def test_a_new_company_boots_empty_with_one_admin(tmp_path, own_state, name, admin):
    path, token = start_company(tmp_path / "co", name, admin=admin)
    h = load_config(path)
    u = h.authenticate(token)
    assert (h.settings.enterprise_name, u.id, u.admin) == (name, admin, True) and list(h.settings.users) == [admin]
    assert not h.catalogue.entries and not h.registry.all() and not h.kernels.all()
    assert h.state_dir == tmp_path / "co" / "state" and h.data_dir == tmp_path / "co" / "data"
    assert token not in path.read_text() and path.stat().st_mode & 0o077 == 0


def test_the_first_admin_can_fill_a_new_company_and_get_an_answer(tmp_path, own_state, monkeypatch):
    from fastapi.testclient import TestClient

    from kharness.api import create_app

    from .conftest import ScriptedAdapter

    path, token = start_company(tmp_path / "co", "Fresh", local_model="any")
    h = load_config(path)
    find = [("grep", {"pattern": "rate"})]
    answer = "The rate is 7 [[src:{}]]."

    def quote(messages):
        hits = json.loads(next(m.content for m in reversed(messages) if m.role == "tool"))
        return [("read_rows", {"file_id": hits[0]["file_id"]})]

    def say(messages):
        row = json.loads(next(m.content for m in reversed(messages) if m.role == "tool"))["rows"][0]
        return answer.format(row["value"]["pointer"])

    h.router.adapters["local"] = ScriptedAdapter([SCOPE, find, quote, say])
    c = TestClient(create_app(h))
    who = {"Authorization": f"Bearer {token}"}
    up = c.post(
        "/api/files", headers=who, files={"file": ("a.csv", b"item,value\nrate,7\n")}, data={"data_class": "internal"}
    )
    assert up.status_code == 200, up.text
    r = c.post("/api/ask", headers=who, json={"question": "What is the rate?", "conversation_id": "c1"}).json()
    assert r["answer"] == "The rate is 7 [1]." and r["sources"][0]["kind"] == "file" and not r["removed"]


def test_the_shipped_models_are_the_ones_a_new_company_gets():
    shipped = json.loads((ROOT / "deploy" / "harness.json").read_text())
    template = json.loads(TEMPLATE.read_text())
    assert (
        template == {k: shipped[k] for k in template} and "users" not in template and "enterprise_name" not in template
    )


@pytest.mark.parametrize("url", ["http://localhost:11434/v1", "https://models.internal/v1"])
def test_a_local_model_serves_every_data_class_and_comes_last(tmp_path, own_state, url):
    path, _ = start_company(tmp_path / "co", "Fresh", local_model="mine:7b", local_url=url)
    cfg = read_config(path)
    local = next(m for m in cfg.models if m.name == "local")
    assert local.model == "mine:7b" and set(local.data_classes) == {"public", "internal", "confidential", "restricted"}
    assert next(p for p in cfg.providers if p.name == "local").base_url == url
    assert all(names[-1] == "local" and len(names) > 1 for names in cfg.roles.values())
    assert [m.name for m in load_config(path).router.candidates("orchestrator", {"restricted"})] == ["local"]


@pytest.mark.parametrize("there", ["file", "folder with a file"])
def test_nothing_that_is_there_is_written_over(tmp_path, there):
    target = tmp_path / "co"
    if there == "file":
        target.write_text("mine")
    else:
        target.mkdir()
        (target / "harness.json").write_text("mine")
    with pytest.raises(ConfigError, match="not an empty folder"):
        start_company(target, "Fresh")
    assert (target if there == "file" else target / "harness.json").read_text() == "mine"


@pytest.mark.parametrize("bad", [{"name": " "}, {"name": "x", "admin": "a b"}, {"name": "x", "scope": ""}])
def test_a_bad_answer_writes_nothing(tmp_path, bad):
    with pytest.raises(ConfigError, match="invalid config"):
        start_company(tmp_path / "co", **bad)
    assert not (tmp_path / "co").exists()


# ---------- backup and restore ----------
def used(deployment):
    """A deployment with a bit of everything in its state."""
    c, h, _ = client(deployment, [SCOPE, "An answer."])
    lea = add(c, groups=["finance"])
    c.patch(f"{URL}/sara", headers=OMAR, json={"disabled": True})
    c.post("/api/files", headers=lea, files={"file": ("n.csv", b"a,b\n1,2\n")}, data={"data_class": "restricted"})
    c.post("/api/ask", headers=lea, json={"question": "q", "conversation_id": "c1"})
    return h, lea


def contents(folder):
    return {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != LOCK
    }


@pytest.mark.parametrize("absent", [True, False])
def test_a_restored_deployment_is_the_one_that_was_backed_up(tmp_path, deployment, absent):
    h, lea = used(deployment)
    before, archive = contents(h.state_dir), tmp_path / "out" / "b.tar.gz"
    write_backup(h.state_dir, archive, "Enterprise")
    assert archive.stat().st_mode & 0o077 == 0 and [p.name for p in archive.parent.iterdir()] == ["b.tar.gz"]
    shutil.rmtree(h.state_dir)
    if not absent:  # emptied by hand: `mv state/* aside/` leaves the hidden lock file
        h.state_dir.mkdir()
        (h.state_dir / LOCK).touch()
    restore_backup(archive, h.state_dir, "Enterprise")
    after = contents(h.state_dir)
    assert {k: v for k, v in after.items() if k not in (LOG, ANCHOR)} == {
        k: v for k, v in before.items() if k not in (LOG, ANCHOR)
    }
    assert after[LOG].startswith(before[LOG]) and AuditLog.open_readonly(h.state_dir / LOG).verify()[0]
    assert json.loads(after[LOG].splitlines()[-1])["kind"] == "state_restored"
    c, _, _ = client(deployment)
    assert me(c, lea)["id"] == "lea" and me(c, SARA) == 401
    assert "restricted" in {f["data_class"] for f in c.get("/api/files", headers=lea).json()}


def test_a_backup_beside_the_running_server_is_whole(tmp_path, deployment):
    h, _ = used(deployment)
    omar, stop = h.settings.users["omar"], threading.Event()

    def work():
        n = 0
        while not stop.is_set():
            n += 1
            h.people.change(omar, "lea", name=f"L{n}")
            note = ("user_correction", {"correction": "x"}, "t", {"internal"}, lambda ref: ref)
            h.notebook.save("lea", f"c{n}", "chat", *note)
            h.notebook.end_chat("lea", f"c{n}")
        return n

    with ThreadPoolExecutor(1) as pool:
        busy = pool.submit(work)
        try:
            for n in range(12):
                write_backup(h.state_dir, tmp_path / f"{n}.tar.gz", "Enterprise")
        finally:
            stop.set()
        assert busy.result() > 1
    for n in range(12):
        made = restore_backup(tmp_path / f"{n}.tar.gz", tmp_path / f"s{n}", "Enterprise")
        assert made["audit_intact"], made["audit_message"]
        assert json.loads((tmp_path / f"s{n}" / "users.json").read_text())["kind"] == "users"


@pytest.mark.parametrize("change", ["upload", "save"])
def test_a_backup_waits_for_a_change_of_several_files(tmp_path, deployment, monkeypatch, change):
    h, _ = used(deployment)
    lea, target = h.settings.users["lea"], h.state_dir / "uploads" / "lea" / "n.csv"
    waited = []

    def halfway(*args):
        """The change is half made: the backup starts now and must not end before the change does."""
        running.append(pool.submit(write_backup, h.state_dir, tmp_path / "b.tar.gz", "Enterprise"))
        waited.append(wait(running, 0.3).not_done)
        return original(*args)

    running = []
    where, name = {"upload": (h.catalogue, "place"), "save": (h.kernels, "dump")}[change]
    original = getattr(where, name)
    monkeypatch.setattr(where, name, halfway)
    with ThreadPoolExecutor(1) as pool:
        if change == "upload":
            h.upload(lea, "n.csv", b"a,b\n8,9\n", [], "confidential")
        else:
            h.save_state()
        running[0].result()
    assert waited[0]
    restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    rule = json.loads((tmp_path / "s" / "permissions.json").read_text())["items"]["uploads/lea/n.csv"]
    got = (tmp_path / "s" / "uploads" / "lea" / "n.csv").read_bytes(), rule["data_class"]
    assert got == (target.read_bytes(), "confidential" if change == "upload" else "restricted")


@pytest.mark.parametrize("change", ["a deleted file", "a disabled person"])
def test_a_backup_holds_all_of_a_change_or_none_of_it(tmp_path, deployment, monkeypatch, change):
    h, _ = used(deployment)
    lea, omar = h.settings.users["lea"], h.settings.users["omar"]
    fid = h.catalogue.file_id_for("uploads/lea/n.csv")
    file, chats = h.state_dir / "uploads" / "lea" / "n.csv", h.state_dir / "conversations"
    assert file.exists() and len(list(chats.iterdir())) == 1
    waited, running = [], []

    def halfway(*args):  # the rule is gone, or the person is out, and the file or the chats are still there
        running.append(pool.submit(write_backup, h.state_dir, tmp_path / "b.tar.gz", "Enterprise"))
        waited.append(wait(running, 0.3).not_done)
        return original(*args)

    where, name = (h.catalogue, "remove") if change == "a deleted file" else (h.conversations, "end_all")
    original = getattr(where, name)
    monkeypatch.setattr(where, name, halfway)
    with ThreadPoolExecutor(1) as pool:
        if change == "a deleted file":
            h.delete_file(lea, fid)
        else:
            h.people.change(omar, "lea", disabled=True)
        running[0].result()
    assert waited[0]
    restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    restored = contents(tmp_path / "s")
    assert ("uploads/lea/n.csv" in restored) is (change != "a deleted file")
    assert any(name.startswith("conversations/") for name in restored) is (change == "a deleted file")


def test_a_chat_keeps_its_last_use_and_ends_at_a_full_line(tmp_path, deployment):
    h, _ = used(deployment)
    h.conversations.record("lea", "c0", "Older?", "Yes.", ["internal"])
    [older, newer] = sorted((h.state_dir / "conversations").iterdir(), key=lambda p: b'"c1"' in p.read_bytes())
    os.utime(older, (1_800_000_000, 1_800_000_000.25))
    os.utime(newer, (1_800_000_100, 1_800_000_100.5))
    whole = newer.read_bytes()
    with newer.open("ab") as fh:
        fh.write(b'{"question": "half a li')  # a turn on its way to the disk
    os.utime(newer, (1_800_000_100, 1_800_000_100.5))
    (h.state_dir / "uploads" / "lea" / ".incoming-1.csv").write_bytes(b"a,b\n")  # an upload still being read
    (h.state_dir / "uploads" / "lea" / "last.csv").write_bytes(b"a,b\n1,2")  # no line end: that is how it is
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    chats = tmp_path / "s" / "conversations"
    assert (chats / newer.name).read_bytes() == whole
    assert [(chats / p.name).stat().st_mtime for p in (older, newer)] == [1_800_000_000.25, 1_800_000_100.5]
    assert sorted(p.name for p in (tmp_path / "s" / "uploads" / "lea").iterdir()) == ["last.csv", "n.csv"]
    assert (tmp_path / "s" / "uploads" / "lea" / "last.csv").read_bytes() == b"a,b\n1,2"


def test_a_backup_never_holds_half_an_upload(tmp_path, deployment):
    h, _ = used(deployment)
    lea, stop = h.settings.users["lea"], threading.Event()
    texts = [(bytes([65 + n]) * 99 + b"\n") * 30_000 for n in range(2)]

    def work():
        while not stop.is_set():
            for text in texts:
                h.upload(lea, "big.txt", text, [], "internal")

    h.upload(lea, "big.txt", texts[0], [], "internal")
    with ThreadPoolExecutor(1) as pool:
        busy = pool.submit(work)
        try:
            for n in range(6):
                write_backup(h.state_dir, tmp_path / f"{n}.tar.gz", "Enterprise")
        finally:
            stop.set()
        busy.result()
    for n in range(6):
        restore_backup(tmp_path / f"{n}.tar.gz", tmp_path / f"s{n}", "Enterprise")
        assert (tmp_path / f"s{n}" / "uploads" / "lea" / "big.txt").read_bytes() in texts


@pytest.mark.parametrize("failure", [OSError(errno.ENOLCK, "no locks"), OSError(errno.EIO, "disk")])
def test_without_file_locks_a_backup_needs_the_word_that_the_server_is_stopped(
    tmp_path, deployment, monkeypatch, failure
):
    h, _ = used(deployment)

    def no_lock(*_):
        raise failure

    monkeypatch.setattr("kharness.state.fcntl.flock", no_lock)
    refused = BackupError if failure.errno == errno.ENOLCK else OSError
    with pytest.raises(refused, match="--server-stopped" if refused is BackupError else "disk"):
        write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    assert not list(tmp_path.glob("*.gz")) and not list(h.state_dir.glob(".backup-*"))
    if refused is BackupError:
        write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise", server_stopped=True)
        h.upload(h.settings.users["lea"], "more.csv", b"a\n1\n", [], "internal")  # the server itself goes on
        assert (tmp_path / "b.tar.gz").exists()


def test_the_locks_are_ones_a_network_file_system_gives(tmp_path, deployment, monkeypatch):
    """NFS, as on AWS, gives a shared lock only on a file open for reading and an exclusive one only for writing."""
    real, asked = fcntl.flock, set()

    def flock(fh, how):
        kind, mode = how & ~fcntl.LOCK_NB, fcntl.fcntl(fh, fcntl.F_GETFL) & os.O_ACCMODE
        if mode == (os.O_WRONLY if kind == fcntl.LOCK_SH else os.O_RDONLY):
            raise OSError(errno.EBADF, "Bad file descriptor")
        asked.add(kind)
        real(fh, how)

    monkeypatch.setattr("kharness.state.fcntl.flock", flock)
    h, _ = used(deployment)
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    assert asked == {fcntl.LOCK_SH, fcntl.LOCK_EX}


def test_every_damaged_byte_near_the_end_of_an_archive_is_found_before_anything_is_put_in_place(tmp_path, deployment):
    h, _ = used(deployment)
    archive, bad = tmp_path / "b.tar.gz", tmp_path / "bad.tar.gz"
    write_backup(h.state_dir, archive, "Enterprise")
    data = archive.read_bytes()
    for at in range(len(data) - 200, len(data)):  # where the manifest ends and the archive's own checksum stands
        for flip in (1, 128):
            bad.write_bytes(data[:at] + bytes([data[at] ^ flip]) + data[at + 1 :])
            try:
                same = gzip.decompress(bad.read_bytes()) == gzip.decompress(data)  # a bit that only fills a byte up
            except (OSError, EOFError, zlib.error):
                same = False
            if not same:
                with pytest.raises(BackupError, match="was not restored"):
                    restore_backup(bad, tmp_path / "s", "Enterprise")
                assert not (tmp_path / "s").exists()


def test_a_restore_that_cannot_be_recorded_puts_nothing_in_place(tmp_path, deployment, monkeypatch):
    h, _ = used(deployment)
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")

    def full(*_):
        raise OSError(errno.ENOSPC, "no space left")

    monkeypatch.setattr(AuditLog, "append", full)
    with pytest.raises(BackupError, match="no space left"):
        restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    assert not (tmp_path / "s").exists()


def test_a_backup_gives_up_when_the_state_never_comes_to_rest(tmp_path):
    busy = pytest.raises(StateError, match="in use for")
    with state_lock(tmp_path), state_lock(tmp_path), busy, state_lock(tmp_path, alone=True, seconds=0.05):
        pass  # the first two are changes, which do not wait for each other
    with state_lock(tmp_path, alone=True) as held:
        assert held


def test_a_file_system_without_hard_links_is_backed_up_by_copying(tmp_path, deployment, monkeypatch):
    h, _ = used(deployment)
    link = os.link

    def no_links_in_the_state(source, target):
        if h.state_dir in Path(target).parents:
            raise PermissionError("no hard links here")
        link(source, target)

    monkeypatch.setattr("kharness.backup.os.link", no_links_in_the_state)
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    assert contents(tmp_path / "s").keys() == contents(h.state_dir).keys()
    assert all(p.stat().st_mode & 0o077 == 0 for p in (tmp_path / "s").rglob("*.json"))


def test_a_linked_folder_is_named_not_left_out(tmp_path, deployment):
    h, _ = used(deployment)
    (h.state_dir / "uploads").rename(tmp_path / "elsewhere")
    (h.state_dir / "uploads").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(BackupError, match="uploads is a link"):
        write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")


def test_the_anchor_is_read_before_everything_and_the_log_after_it(deployment):
    h, _ = used(deployment)
    names = list(_paths(h.state_dir))
    assert names[0] == ANCHOR and names[-1] == LOG and len(names) == len(set(names)) == len(contents(h.state_dir))
    (h.state_dir / ".users.json.abc.tmp").write_text("{")
    (h.state_dir / ".backup-killed").mkdir()
    (h.state_dir / ".backup-killed" / "users.json").write_text("{}")
    assert list(_paths(h.state_dir)) == names


@pytest.mark.parametrize("size", [0, 5, 2 * BLOCK])
def test_a_long_unfinished_line_is_left_out(size):
    text = b"one\n" + b"x" * size
    fh = io.BytesIO(text + b"\nlater")
    assert _full_lines(fh, len(text)) == 4 and fh.tell() == 0
    assert _full_lines(io.BytesIO(b"x" * size), size) == 0


def test_a_file_deleted_while_the_backup_runs_is_left_out(tmp_path, deployment, monkeypatch):
    h, _ = used(deployment)
    names = list(_paths(h.state_dir))
    monkeypatch.setattr("kharness.backup._paths", lambda _: ["notebook/chat/gone.json", *names])
    made = write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    assert list(made["files"]) == names


@pytest.mark.parametrize("tail", [b'{"ts": 1, "ki', b""])
def test_the_copied_log_ends_at_a_full_line(tmp_path, deployment, tail):
    h, _ = used(deployment)
    log = h.state_dir / LOG
    whole = log.read_bytes()
    log.write_bytes(whole + tail)  # an entry being written while the backup reads
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")
    kinds = [json.loads(x)["kind"] for x in (tmp_path / "s" / LOG).read_bytes().splitlines()]
    assert (
        kinds[-1] == "state_restored" and "audit_recovered" not in kinds and len(kinds) == len(whole.splitlines()) + 1
    )


def rewritten(archive, change):
    """The archive with its members run through `change(name, data)`, which returns what to put there."""
    with tarfile.open(archive) as tar:
        members = [(m.name, tar.extractfile(m).read()) for m in tar.getmembers()]
    with tarfile.open(archive, "w:gz") as tar:
        for name, data in members:
            for new, body in change(name, data):
                info = tarfile.TarInfo(new)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))


def relabelled(**fields):
    return lambda n, d: [(n, json.dumps(json.loads(d) | fields).encode() if n == MANIFEST else d)]


USERS = "state/users.json"
ABSOLUTE = "/no-such-folder-here/evil"
DAMAGE = {
    "a changed file": (lambda n, d: [(n, d + b" " if n == USERS else d)], "users.json"),
    "a missing file": (lambda n, d: [] if n == USERS else [(n, d)], "users.json"),
    "an extra file": (lambda n, d: [(n, d), ("state/extra", b"x")] if n == USERS else [(n, d)], "extra"),
    "a way out": (lambda n, d: [("state/../../evil", d), (n, d)] if n == USERS else [(n, d)], "none of a state"),
    "an absolute path": (
        lambda n, d: [("state/" + ABSOLUTE, d), (n, d)] if n == USERS else [(n, d)],
        "none of a state",
    ),
    "the restore's own folder": (
        lambda n, d: [(f"state/{STAGE}/evil", d), (n, d)] if n == USERS else [(n, d)],
        "none of a state",
    ),
    "no name": (lambda n, d: [("state/.", d), (n, d)] if n == USERS else [(n, d)], "none of a state"),
    "a manifest too deep to read": (lambda n, d: [(n, b"[" * 200_000 if n == MANIFEST else d)], "RecursionError"),
    "a file outside": (lambda n, d: [("elsewhere", d), (n, d)] if n == USERS else [(n, d)], "none of a state"),
    "no manifest": (lambda n, d: [] if n == MANIFEST else [(n, d)], "no manifest"),
    "more after the manifest": (lambda n, d: [(n, d), ("state/x", b"")] if n == MANIFEST else [(n, d)], "follows"),
    "another format": (relabelled(format=2), "format is 2"),
    "no time": (
        lambda n, d: [(n, d.replace(b'"created"', b'"creation"') if n == MANIFEST else d)],
        "KeyError: 'created'",
    ),
    "a time that is none": (relabelled(created="today"), "'today' as the time"),
    "another company": (relabelled(enterprise_name="Other"), "'Other'"),
}


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("existed", [True, False])
def test_a_damaged_or_foreign_archive_restores_nothing(tmp_path, deployment, damage, existed):
    h, _ = used(deployment)
    archive, target = tmp_path / "b.tar.gz", tmp_path / "in" / "s"
    write_backup(h.state_dir, archive, "Enterprise")
    change, message = DAMAGE[damage]
    rewritten(archive, change)
    target.parent.mkdir()
    if existed:
        target.mkdir()
    with pytest.raises(BackupError, match=message):
        restore_backup(archive, target, "Enterprise")
    assert target.exists() is existed and not contents(tmp_path / "in") and not (tmp_path / "evil").exists()


@pytest.mark.parametrize("at", [0.2, 0.5, 0.8])
def test_damaged_bytes_anywhere_restore_nothing_and_a_good_archive_still_can(tmp_path, deployment, at):
    h, _ = used(deployment)
    (h.state_dir / "uploads" / "lea" / "r.pdf").write_bytes(os.urandom(200_000) + b"abc" * 100_000)
    archive, bad = tmp_path / "b.tar.gz", tmp_path / "bad.tar.gz"
    write_backup(h.state_dir, archive, "Enterprise")
    data = archive.read_bytes()
    start = int(len(data) * at)
    for width in (1, 512, 20_000):
        flipped = bytes(b ^ 255 for b in data[start : start + width])
        bad.write_bytes(data[:start] + flipped + data[start + width :])
        with pytest.raises(BackupError, match="was not restored"):
            restore_backup(bad, tmp_path / "s", "Enterprise")
        assert not (tmp_path / "s").exists()
    restore_backup(archive, tmp_path / "s", "Enterprise")


@pytest.mark.parametrize("cut", [0.3, 0.9, "not an archive"])
def test_an_archive_cut_short_restores_nothing(tmp_path, deployment, cut):
    h, _ = used(deployment)
    archive = tmp_path / "b.tar.gz"
    write_backup(h.state_dir, archive, "Enterprise")
    data = archive.read_bytes()
    archive.write_bytes(gzip.compress(b"hello") if isinstance(cut, str) else data[: int(len(data) * cut)])
    with pytest.raises(BackupError, match="was not restored"):
        restore_backup(archive, tmp_path / "s", "Enterprise")
    assert not (tmp_path / "s").exists()


def test_a_link_in_an_archive_is_refused(tmp_path):
    with tarfile.open(tmp_path / "b.tar.gz", "w:gz") as tar:
        info = tarfile.TarInfo("state/uploads")
        info.type, info.linkname = tarfile.SYMTYPE, "/etc"
        tar.addfile(info)
    with pytest.raises(BackupError, match="no plain file"):
        restore_backup(tmp_path / "b.tar.gz", tmp_path / "s", "Enterprise")


def test_a_used_state_directory_is_never_restored_over(tmp_path, deployment):
    h, _ = used(deployment)
    write_backup(h.state_dir, tmp_path / "b.tar.gz", "Enterprise")
    before = contents(h.state_dir)
    with pytest.raises(BackupError, match="not empty"):
        restore_backup(tmp_path / "b.tar.gz", h.state_dir, "Enterprise")
    assert contents(h.state_dir) == before


@pytest.mark.parametrize("where", ["existing", "inside", "deep inside"])
def test_a_backup_replaces_no_file_and_does_not_hold_itself(tmp_path, deployment, where):
    h, _ = used(deployment)
    out = {"existing": tmp_path / "b", "inside": h.state_dir / "b", "deep inside": h.state_dir / "x" / "b"}[where]
    if where == "existing":
        out.write_text("mine")
    with pytest.raises(BackupError, match="already exists" if where == "existing" else "inside the state"):
        write_backup(h.state_dir, out, "Enterprise")
    assert out.read_text() == "mine" if where == "existing" else not out.exists()
    assert not list(tmp_path.glob(".b*"))


def test_there_is_nothing_to_back_up_before_the_first_start(tmp_path):
    with pytest.raises(BackupError, match="no state directory"):
        write_backup(tmp_path / "none", tmp_path / "b", "Enterprise")


def test_a_restore_cut_short_is_neither_served_nor_backed_up(tmp_path, deployment):
    h, _ = used(deployment)
    (h.state_dir / STAGE).mkdir()
    with pytest.raises(ConfigError, match="cut short"):
        client(deployment)
    with pytest.raises(BackupError, match="cut short"):
        write_backup(h.state_dir, tmp_path / "b", "Enterprise")


def test_a_log_damaged_before_the_backup_is_restored_as_it_was_and_said(tmp_path, own_state, capsys):
    path, _ = start_company(tmp_path / "co", "Fresh")
    h = load_config(path)
    for n in range(3):
        h.audit.append("test", {"n": n})
    log = h.state_dir / LOG
    log.write_bytes(b"".join(log.read_bytes().splitlines(keepends=True)[:1]))
    cli.main(["backup", "--config", str(path), "--out", str(tmp_path / "b.tar.gz")])
    shutil.rmtree(log.parent)
    cli.main(["restore", "--config", str(path), "--from", str(tmp_path / "b.tar.gz")])
    assert "WARNING: the audit log was already damaged" in capsys.readouterr().out


# ---------- the commands ----------
def test_start_back_up_and_restore_through_the_commands(tmp_path, own_state):
    made = run_cli("init", str(tmp_path / "co"), "--name", "Fresh", "--admin", "boss", "--local-model", "m")
    assert made.returncode == 0 and "ANTHROPIC_API_KEY" in made.stdout, made.stderr
    config, out = str(tmp_path / "co" / "harness.json"), str(tmp_path / "b.tar.gz")
    token = made.stdout.split("shown only now):")[1].split()[0]
    assert load_config(tmp_path / "co" / "harness.json").authenticate(token).id == "boss"
    assert run_cli("check-config", "--config", config).returncode == 0
    assert run_cli("backup", "--config", config, "--out", out).returncode == 0
    refused = run_cli("restore", "--config", config, "--from", out)
    assert refused.returncode == 2 and "not empty" in refused.stderr and "Traceback" not in refused.stderr
    (tmp_path / "co" / "state").rename(tmp_path / "old")
    assert run_cli("restore", "--config", config, "--from", out).returncode == 0
    assert run_cli("verify-audit", "--config", config).stdout.startswith("OK")
    again = run_cli("init", str(tmp_path / "co"), "--name", "Fresh")
    assert again.returncode == 2 and "nothing was written" in again.stderr
