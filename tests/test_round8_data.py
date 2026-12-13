"""Parse caps, scanned-page warnings, concurrent ingest, bounded call records and the audit tail."""

import threading
import zipfile

import openpyxl
import pytest

from kharness.audit import AuditLog
from kharness.catalogue import Catalogue, ParseLimits, PermissionsManifest, parse_file
from kharness.formulas import FormulaRegistry
from kharness.sandbox import Sandbox, SandboxError

from .conftest import make_harness
from .pdfmaker import make_pdf

OPEN = PermissionsManifest({"*": {"owner": "a", "readers": ["*"]}})


def _xlsx(path, rows, cols):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in range(rows):
        ws.append([r * cols + c for c in range(cols)])
    wb.save(path)
    return path


# ---------------------------------------------------------------- caps (H8)
@pytest.mark.parametrize(("rows", "cols", "cap"), [(30, 10, 200), (5, 50, 100)])
def test_a_workbook_over_the_cell_cap_is_refused(tmp_path, rows, cols, cap):
    p = _xlsx(tmp_path / "big.xlsx", rows, cols)
    with pytest.raises(ValueError, match=f"more than {cap} cells"):
        parse_file(p, "f", "v" * 8, ParseLimits(max_cells=cap))
    assert parse_file(p, "f", "v" * 8, ParseLimits(max_cells=rows * cols)).tables[0].rows


@pytest.mark.parametrize("cap", [1_000, 4_000])
def test_a_workbook_that_unpacks_past_the_cap_is_refused_before_parsing(tmp_path, cap):
    p = _xlsx(tmp_path / "w.xlsx", 2, 2)
    with zipfile.ZipFile(p) as zf:
        unpacked = sum(i.file_size for i in zf.infolist())
    assert unpacked > cap
    with pytest.raises(ValueError, match="unpacks to"):
        parse_file(p, "f", "v" * 8, ParseLimits(max_unzipped_bytes=cap))


@pytest.mark.parametrize(("pages", "cap"), [(3, 2), (6, 5)])
def test_a_pdf_over_the_page_cap_is_refused(tmp_path, pages, cap):
    p = tmp_path / "d.pdf"
    p.write_bytes(make_pdf([f"page {i}" for i in range(pages)]))
    with pytest.raises(ValueError, match=f"more than {cap}"):
        parse_file(p, "f", "v" * 8, ParseLimits(max_pages=cap))
    assert len(parse_file(p, "f", "v" * 8, ParseLimits(max_pages=pages)).paragraphs) == pages


def test_the_cap_is_listed_as_a_parse_failure(tmp_path):
    _xlsx(tmp_path / "big.xlsx", 20, 20)
    c = Catalogue(tmp_path, OPEN, limits=ParseLimits(max_cells=50))
    c.ingest_all()
    assert c.entries == {} and "more than 50 cells" in c.failure_list()["big.xlsx"]


# ---------------------------------------------------------------- scanned pages (H9)
@pytest.mark.parametrize(("pages", "blank"), [(["Total 12", None, "Done"], "2"), ([None, None], "1, 2")])
def test_pdf_pages_without_a_text_layer_are_reported(tmp_path, pages, blank):
    (tmp_path / "scan.pdf").write_bytes(make_pdf(pages))
    c = Catalogue(tmp_path, OPEN)
    c.ingest_all()
    entry = c.snapshot()[0]
    assert entry.warnings == [f"no text layer on page(s) {blank}: scanned pages are not read, so they hold no sources"]
    sb = Sandbox(c, "a", set())
    if any(pages):
        out = sb.read_span(entry.file_id)
        assert out["warnings"] == entry.warnings
        assert all(set(p) == {"text", "pointer"} for p in out["paragraphs"])
    else:
        with pytest.raises(SandboxError, match="no text layer"):
            sb.read_span(entry.file_id)


def test_a_pdf_with_every_page_readable_has_no_warning(tmp_path):
    (tmp_path / "ok.pdf").write_bytes(make_pdf(["One", "Two"]))
    c = Catalogue(tmp_path, OPEN)
    c.ingest_all()
    assert c.snapshot()[0].warnings == []


# ---------------------------------------------------------------- concurrency (H4)
def test_uploads_and_reads_on_many_threads_never_race(tmp_path):
    for i in range(5):
        (tmp_path / f"seed{i}.csv").write_text(f"a,b\n{i},{i}\n")
    c = Catalogue(tmp_path, OPEN)
    c.ingest_all()
    errors: list[BaseException] = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                ids = c.permitted("a", set())
                c.query("a b", ids)
                for fid in ids:
                    Sandbox(c, "a", set())._file(fid)
        except BaseException as exc:  # noqa: BLE001 - the test reports whatever a reader thread raised
            errors.append(exc)

    def writer(n):
        try:
            for i in range(40):
                p = tmp_path / f"w{n}_{i}.csv"
                p.write_text(f"x,y\n{i},{n}\n")
                c.ingest(p)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    readers = [threading.Thread(target=reader) for _ in range(4)]
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join()
    stop.set()
    for t in readers:
        t.join()
    assert errors == [] and len(c.snapshot()) == 5 + 3 * 40


def _interleave(start_reader, write, wait=0.5):
    """Run write() on another thread at the moment the reader is mid-iteration, then let the reader finish.

    With the lock in place the writer waits for the reader, the wait times out and the reader completes; without
    it, the writer changes the dict under the reader's iteration.
    """
    done = threading.Event()
    writers: list[threading.Thread] = []

    def hook():
        if not writers:
            writers.append(threading.Thread(target=lambda: (write(), done.set())))
            writers[0].start()
            done.wait(wait)

    start_reader(hook)
    for t in writers:
        t.join()


@pytest.mark.parametrize("new_files", [1, 3])
def test_an_ingest_never_changes_the_catalogue_under_a_reader(tmp_path, new_files):
    for i in range(4):
        (tmp_path / f"seed{i}.csv").write_text(f"a,b\n{i},{i}\n")
    c = Catalogue(tmp_path, OPEN)
    c.ingest_all()
    real = c.can_read

    def run(hook):
        def slow_can_read(*a, **k):
            hook()
            return real(*a, **k)

        c.can_read = slow_can_read
        c.permitted("a", set())

    def write():
        for n in range(new_files):
            p = tmp_path / f"new{n}.csv"
            p.write_text("x\n1\n")
            c.ingest(p)

    _interleave(run, write)
    assert len(c.snapshot()) == 4 + new_files


@pytest.mark.parametrize("saves", [1, 2])
def test_a_formula_save_never_changes_the_registry_under_a_reader(deployment, saves):
    from kharness.formulas import Formula

    h, _, _ = make_harness(deployment, [])
    reg = h.registry
    base = reg.get("enterprise.net_margin").to_dict()
    hook_box: list = []

    class Hooked(Formula):
        @property
        def namespace(self):
            if hook_box:
                hook_box[0]()
            return "user.zed"

        @namespace.setter
        def namespace(self, value):
            pass

    hooked = Hooked.from_dict({**base, "name": "hooked", "quantity": "hooked_q"})
    hooked.__class__ = Hooked
    reg._formulas["user.zed.hooked"] = hooked

    def run(hook):
        hook_box.append(hook)
        reg.enterprise()

    def write():
        for i in range(saves):
            reg.save(Formula.from_dict({**base, "name": f"m{i}", "namespace": "user.sara", "quantity": f"q{i}"}))

    _interleave(run, write)
    assert all(reg.get(f"user.sara.m{i}") for i in range(saves))


def test_formula_saves_and_calls_on_many_threads_never_race(deployment):
    h, _, _ = make_harness(deployment, [])
    errors: list[BaseException] = []
    base = h.registry.get("enterprise.net_margin")

    def caller():
        try:
            for _ in range(200):
                h.registry.index("sara")
                h.registry.call(
                    "enterprise.net_margin",
                    {"revenue": {"value": 10, "unit": "USD"}, "cost": {"value": 5, "unit": "USD"}},
                    "sara",
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def saver(n):
        try:
            for i in range(30):
                f = type(base).from_dict(
                    {**base.to_dict(), "name": f"m_{n}_{i}", "namespace": "user.sara", "quantity": f"q_{n}_{i}"}
                )
                h.registry.save(f)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=caller) for _ in range(3)] + [
        threading.Thread(target=saver, args=(n,)) for n in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# ---------------------------------------------------------------- bounded records and the audit tail (H10)
@pytest.mark.parametrize(("limit", "calls"), [(3, 10), (50, 60)])
def test_the_registry_keeps_only_the_newest_call_records(deployment, limit, calls):
    h, _, _ = make_harness(deployment, [])
    reg = FormulaRegistry(max_calls=limit)
    reg.load([f.to_dict() for f in h.registry.enterprise()])
    ids = [
        reg.call(
            "enterprise.net_margin",
            {"revenue": {"value": 10 + i, "unit": "USD"}, "cost": {"value": 5, "unit": "USD"}},
            "u",
        ).id
        for i in range(calls)
    ]
    assert len(reg.calls) == limit and ids[-1] in reg.calls and ids[0] not in reg.calls


def test_a_turn_keeps_its_own_calls_after_the_registry_forgets_them(deployment):
    from .test_end_to_end import margin_script

    h, _, _ = make_harness(deployment, margin_script())
    h.registry.calls.limit = 0  # the registry's window keeps nothing
    r = h.ask(h.settings.users["sara"], "North net margin in October?", "c1")
    assert r.removed == [] and any(s["kind"] == "formula" for s in r.sources)
    entry = h.audit.tail(1)[0]["record"]
    assert entry["formula_calls"] and entry["formula_calls"][0]["formula"] == "enterprise.net_margin"


@pytest.mark.parametrize(("entries", "n"), [(500, 3), (40, 40)])
def test_the_audit_tail_reads_only_the_end_of_the_log(tmp_path, monkeypatch, entries, n):
    log = AuditLog(tmp_path / "audit.jsonl")
    for i in range(entries):
        log.append("event", {"user": "u" if i % 2 else "v", "i": i, "pad": "x" * 300})
    size = (tmp_path / "audit.jsonl").stat().st_size
    read: list[int] = []
    real_open = open

    def counting_open(path, mode="r", *a, **k):
        fh = real_open(path, mode, *a, **k)
        if str(path).endswith("audit.jsonl") and "b" in mode:
            orig = fh.read

            def read_counted(size=-1):
                data = orig(size)
                read.append(len(data))
                return data

            fh.read = read_counted
        return fh

    monkeypatch.setattr("builtins.open", counting_open)
    got = log.tail(n, "u")
    assert [e["record"]["i"] for e in got] == [i for i in range(entries) if i % 2][-n:]
    if entries > 100:
        assert sum(read) < size / 4


def test_tail_of_a_missing_or_empty_log(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl")
    assert log.tail(5) == []
    log.append("one", {"user": "u"})
    assert [e["kind"] for e in log.tail(5)] == [e["kind"] for e in log.tail(50)]
