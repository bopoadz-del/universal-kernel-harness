"""The spreadsheet writer: typed cells, the change shown first, one write, and the written cells as spans."""

import httpx
import pytest

from kharness.config import ConfigError, SpreadsheetSpec
from kharness.contract import DENIED, FAILED, INVALID, OK, UNKNOWN, Refusal
from kharness.harness import build_sheets
from kharness.orchestrator import MAX_WRITTEN_ROWS
from kharness.providers.google_sheets import column_letters

from .conftest import make_harness
from .services import SECRETS, connect, sheets_config
from .test_conformance import REVENUE
from .test_doors_contract import run, session, traces
from .test_end_to_end import FID, SCOPE_OK


def ready(deployment, monkeypatch, **changes):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch, sheets=sheets_config(**changes))
    s = session(h)
    run(s, "read_rows", file_id=FID)
    return h, services, s


def ask(s, *cells, **more):
    return run(s, "write_sheet", sheet="register", cells=list(cells), **more)


def approve(h, out):
    return h.egress.decide(h.settings.users["sara"], out["action"]["id"], True)


ITEM = {"column": "item", "text": "sand"}
AMOUNT = {"column": "amount", "number": 1200000, "source": f"src:{REVENUE}"}


def test_the_change_is_shown_before_and_written_only_after_the_approval(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, AMOUNT, {"column": "paid", "boolean": True}, {"column": "due", "date": "2026-12-01"}, row=2)
    assert out["status"] == DENIED
    assert out["action"]["shown"] == {
        "sheet": "register",
        "row": 2,
        "changes": [
            {"column": "amount", "before": 4500, "after": 1200000},
            {"column": "due", "before": "2026-10-01", "after": "2026-12-01"},
            {"column": "paid", "before": False, "after": True},
        ],
    }
    assert services.writes == 0
    done = approve(h, out)
    assert done.status == OK
    assert services.writes == 1
    assert services.grid[1] == ["steel", 1200000, "2026-12-01", True]
    assert services.grid[2] == ["glass", 700, "2026-10-02", True]
    assert [(p.kind, p.pointer, p.value) for p in done.spans] == [
        ("row", "register!2:amount", 1200000),
        ("row", "register!2:due", "2026-12-01"),
        ("row", "register!2:paid", True),
    ]
    event = traces(h)[-1]
    assert (event["tool"], event["status"], event["consent"]["decision"]) == ("write_sheet", OK, "granted")


def test_a_new_row_goes_below_the_last(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, ITEM, AMOUNT)
    assert out["action"]["shown"]["row"] == "new row"
    assert [c["before"] for c in out["action"]["shown"]["changes"]] == [None, None]
    done = approve(h, out)
    assert (done.fields["row"], [p.pointer for p in done.spans]) == (4, ["register!4:item", "register!4:amount"])
    assert services.grid[3] == ["sand", 1200000, "", ""]


@pytest.mark.parametrize(
    ("cell", "status", "says"),
    [
        ({"column": "amount", "text": "1200000"}, INVALID, "takes exactly one number"),
        ({"column": "amount"}, INVALID, "takes exactly one number; given: none"),
        ({"column": "amount", "number": 5, "text": "5"}, INVALID, "given: number, text"),
        ({"column": "item", "number": 5}, INVALID, "takes exactly one text"),
        ({"column": "paid", "text": "yes"}, INVALID, "takes exactly one boolean"),
        ({"column": "due", "date": "1 December"}, INVALID, "is no date"),
        ({"column": "due", "date": "2026-13-01"}, INVALID, "is no date"),
        ({"column": "price", "number": 5}, INVALID, "no column 'price'; columns: amount, due, item, paid"),
        ({"column": "item", "text": "sand\nand gravel"}, INVALID, "one line"),
        ({"column": "item", "text": ""}, INVALID, "one line"),
        ({"column": "item", "text": "a" * 501}, INVALID, "one line"),
        ({"column": "item", "text": "sand", "source": "src:x"}, INVALID, "only a number takes a source"),
        ({"column": "amount", "number": 1200000}, DENIED, "no verified source: no source"),
        ({"column": "amount", "number": 1200001, "source": f"src:{REVENUE}"}, DENIED, "does not match"),
        ({"column": "amount", "number": 5, "source": "src:nowhere"}, DENIED, "source not verified"),
        ({"column": "amount", "number": 5, "source": "memory:mem_1"}, DENIED, "source not verified"),
        ({"column": "amount", "number": 5, "source": "trust me"}, DENIED, "no source"),
        ({"column": "item", "text": "5,000 USD of sand"}, DENIED, "no verified source"),
        ({"column": "amount", "number": 5, "source": "own:own_1"}, DENIED, "source not verified"),
        ({"column": "amount", "number": 5, "source": "assume:assume_1"}, DENIED, "source not verified"),
    ],
)
def test_a_cell_that_is_not_typed_or_not_verified_is_refused(deployment, monkeypatch, cell, status, says):
    _, services, s = ready(deployment, monkeypatch)
    out = ask(s, cell)
    assert out["status"] == status
    assert says in out["reason"]
    assert services.writes == 0
    assert "action" not in out


def test_a_number_may_come_from_a_formula_a_sheet_or_the_user(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    margin = {"revenue": {"value": 1200000, "unit": "USD"}, "cost": {"value": 900000, "unit": "USD"}}
    calc = run(s, "call_formula", name="enterprise.net_margin", inputs=margin)["call_id"]
    cell = run(s, "read_sheet", sheet="register", first_row=3)["spans"][1]
    s.question = "Put 85 in the register"
    for number, source in ((0.25, f"calc:{calc}"), (700, f"src:{cell['pointer']}"), (85, None)):
        given = {"column": "amount", "number": number} | ({"source": source} if source else {})
        assert approve(h, ask(s, given)).status == OK
    assert [r[1] for r in services.grid[3:]] == [0.25, 700, 85]


@pytest.mark.parametrize("row", [1, 0, -3])
def test_the_header_is_never_written(deployment, monkeypatch, row):
    _, services, s = ready(deployment, monkeypatch)
    assert ask(s, ITEM, row=row)["status"] == INVALID
    assert services.writes == 0


def test_nothing_twice_nothing_empty_and_no_row_that_is_not_there(deployment, monkeypatch):
    _, services, s = ready(deployment, monkeypatch)
    assert "given twice" in ask(s, ITEM, ITEM)["reason"]
    assert "nothing to write" in ask(s)["reason"]
    assert "is empty" in ask(s, ITEM, row=40)["reason"]
    assert services.writes == 0


def test_a_row_somebody_changed_meanwhile_is_not_overwritten(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, ITEM, row=2)
    services.grid[1][1] = 4600  # another cell of the row the user was shown
    done = approve(h, out)
    assert done.status == DENIED
    assert "changed after its user was shown" in done.fields["reason"]
    assert services.writes == 0


def test_a_sheet_somebody_rearranged_is_refused(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, ITEM, row=2)
    services.grid[0] = ["amount", "item", "due", "paid"]
    assert approve(h, out).status == DENIED
    assert "the header of sheet register" in ask(s, ITEM)["reason"]
    assert run(s, "read_sheet", sheet="register")["status"] == DENIED
    assert services.writes == 0


@pytest.mark.parametrize(
    ("trouble", "status"),
    [
        (400, FAILED),
        (500, UNKNOWN),
        (httpx.ReadTimeout("slow"), UNKNOWN),
        (httpx.ConnectError("no route"), FAILED),
        (httpx.Response(200, json={}), UNKNOWN),
        (httpx.Response(200, text="<html>"), UNKNOWN),
    ],
)
@pytest.mark.parametrize("row", [None, 2])
def test_a_write_is_sent_once_whatever_comes_back(deployment, monkeypatch, trouble, status, row):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, ITEM, **({"row": row} if row else {}))
    services.break_next(trouble, on="POST https://sheets")
    done = approve(h, out)
    assert done.status == status
    assert done.spans == []
    assert services.writes == 0
    assert len([r for r in services.requests if r.method == "POST" and r.url.host == "sheets.test"]) == 1


def test_a_write_that_cannot_be_read_back_says_so_and_claims_no_span(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    out = ask(s, ITEM, row=2)
    real = h.sheets.provider.change

    def then_break(*args):
        real(*args)
        services.break_next(*[503] * 3)

    monkeypatch.setattr(h.sheets.provider, "change", then_break)
    done = approve(h, out)
    assert (done.status, done.spans) == (OK, [])
    assert "could not be read back" in done.no_span

    def rounded(target, row, cells):
        real(target, row, cells)
        services.grid[row - 1][0] = "SAND"

    monkeypatch.setattr(h.sheets.provider, "change", rounded)
    done = approve(h, ask(s, {"column": "item", "text": "clay"}, row=2))
    assert (done.status, done.spans) == (OK, [])
    assert "read otherwise now: item" in done.no_span


def test_reads_are_tried_a_few_times_and_no_more(deployment, monkeypatch):
    _, services, s = ready(deployment, monkeypatch)
    services.break_next(503, httpx.ReadTimeout("slow"))
    assert run(s, "read_sheet", sheet="register")["status"] == OK
    before = len(services.requests)
    services.break_next(*[503] * 20)
    out = run(s, "read_sheet", sheet="register")
    assert (out["status"], "503" in out["reason"]) == (FAILED, True)
    assert len(services.requests) == before + 3
    services.break_next(404)
    before = len(services.requests)
    assert run(s, "read_sheet", sheet="register")["status"] == FAILED
    assert len(services.requests) == before + 1  # an answer that will not change is not asked for again


def test_reading_gives_a_span_for_each_filled_cell(deployment, monkeypatch):
    _, services, s = ready(deployment, monkeypatch)
    services.grid.append(["sand", "", "", ""])
    out = run(s, "read_sheet", sheet="register", first_row=3, limit=5)
    assert [(c["row"], c["column"], c["value"]) for c in out["spans"]] == [
        (3, "item", "glass"),
        (3, "amount", 700),
        (3, "due", "2026-10-02"),
        (3, "paid", True),
        (4, "item", "sand"),
    ]
    assert out["columns"][1] == {"name": "amount", "type": "number"}
    empty = run(s, "read_sheet", sheet="register", first_row=50)
    assert (empty["status"], empty["spans"], bool(empty["no_span"])) == (OK, [], True)
    for bad in ({"first_row": 1}, {"limit": 0}, {"limit": 201}):
        assert run(s, "read_sheet", sheet="register", **bad)["status"] == INVALID


def test_a_sheets_class_counts_and_one_no_model_may_have_is_not_read(deployment, monkeypatch):
    sheet = sheets_config()["sheets"][0] | {"data_class": "confidential"}
    _, services, s = ready(deployment, monkeypatch, sheets=[sheet], data_classes=["internal", "confidential"])
    asked = len(services.requests)
    assert "confidential" in run(s, "read_sheet", sheet="register")["reason"]
    assert ask(s, ITEM)["status"] == DENIED
    assert len(services.requests) == asked


def test_the_sign_in_is_kept_until_it_ends(deployment, monkeypatch):
    h, services, s = ready(deployment, monkeypatch)
    run(s, "read_sheet", sheet="register")
    run(s, "read_sheet", sheet="register")
    assert services.sign_ins == 1
    h.sheets.provider._until = 0.0
    run(s, "read_sheet", sheet="register")
    assert services.sign_ins == 2
    h.sheets.provider._until = 0.0
    services.break_next(httpx.Response(200, json={"nothing": 1}))
    assert "no access token" in run(s, "read_sheet", sheet="register")["reason"]


@pytest.mark.parametrize(
    ("index", "letters"), [(0, "A"), (25, "Z"), (26, "AA"), (51, "AZ"), (52, "BA"), (701, "ZZ"), (702, "AAA")]
)
def test_columns_have_the_sheets_own_names(index, letters):
    assert column_letters(index) == letters


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"target": "book1"}, "is not <spreadsheet id>/<tab name>"),
        ({"target": "book1/a/b"}, "is not <spreadsheet id>/<tab name>"),
        ({"columns": [{"name": "a", "type": "text"}] * 2}, "a column name appears twice"),
        ({"columns": [{"name": "a]] 5", "type": "text"}]}, "columns.0.name"),
        ({"columns": [{"name": "a", "type": "formula"}]}, "columns.0.type"),
        ({"data_class": "restricted"}, "data_classes lacks"),
    ],
)
def test_a_wrong_sheet_stops_the_boot(monkeypatch, change, says):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    config = sheets_config(sheets=[sheets_config()["sheets"][0] | change])
    with pytest.raises((ConfigError, ValueError)) as found:
        build_sheets(SpreadsheetSpec.model_validate(config))
    assert says in str(found.value)


def test_an_approved_change_that_cannot_be_checked_first_is_not_made(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    s = session(h)
    s.question = "Set the amount to 12"
    given = [{"column": "item", "text": "Steel"}, {"column": "amount", "number": 12}]
    action = run(s, "write_sheet", sheet="register", cells=given)["action"]["id"]
    before = services.writes
    services.break_next(500, 500, 500)  # every try at reading the header
    outcome = h.egress.decide(h.settings.users["sara"], action, True)
    assert (outcome.status, "nothing was done" in outcome.fields["reason"]) == (FAILED, True)
    assert (h.egress.store.get(action).state, services.writes) == ("failed", before)


NEW_ROW = [{"column": "item", "text": "sand"}, {"column": "amount", "number": 12}, {"column": "paid", "boolean": True}]


@pytest.mark.parametrize("change", ["reordered", "removed", "other sheet", "other type"])
def test_a_config_changed_after_the_approval_was_shown_stops_the_write(deployment, monkeypatch, change):
    h, services, s = ready(deployment, monkeypatch)
    s.question = "Add sand, 12, paid"
    action = run(s, "write_sheet", sheet="register", cells=NEW_ROW)["action"]["id"]
    config = sheets_config()
    (spec,) = config["sheets"]
    if change == "reordered":
        spec["columns"] = [spec["columns"][i] for i in (1, 0, 2, 3)]
        services.grid = [[r[i] for i in (1, 0, 2, 3)] for r in services.grid]
    elif change == "removed":
        spec["columns"] = spec["columns"][:2]
        services.grid = [r[:2] for r in services.grid]
    elif change == "other sheet":
        spec["target"] = "book2/Tab one"
    else:
        spec["columns"][1] = {"name": "amount", "type": "text"}
    h.sheets = build_sheets(SpreadsheetSpec.model_validate(config), services.client)
    outcome = h.egress.decide(h.settings.users["sara"], action, True)
    assert outcome.status == DENIED
    assert "changed after its user was shown the change" in outcome.fields["reason"]
    assert services.writes == 0


def test_a_cell_written_earlier_is_cited_as_it_stands_now(deployment, monkeypatch):
    h, model, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    sara = h.settings.users["sara"]
    s = session(h)
    s.question = "Set steel to 5000"
    action = run(s, "write_sheet", sheet="register", row=2, cells=[{"column": "amount", "number": 5000}])
    assert h.egress.decide(sara, action["action"]["id"], True).status == OK
    services.grid[1][1] = 9000  # somebody corrected it in the sheet
    looks = [[("read_sheet", {"sheet": "register"})], [("list_actions", {})]]
    for said, shown in (("9000", "Steel is 9000 [1]."), ("5000", "Steel is [figure removed].")):
        model.script += [SCOPE_OK, *looks, f"Steel is {said} [[src:register!2:amount]]."]
        assert h.ask(sara, "What is steel?", "c1").answer == shown


def test_a_written_cell_is_no_source_for_who_may_not_read_the_sheet_or_when_it_cannot_be_read(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    s = session(h)
    s.question = "Set steel to 5000"
    action = run(s, "write_sheet", sheet="register", row=2, cells=[{"column": "amount", "number": 5000}])
    h.egress.decide(h.settings.users["sara"], action["action"]["id"], True)
    assert [x["value"] for x in run(session(h), "list_actions")["spans"]] == [5000]
    services.break_next(404)
    out = run(session(h), "list_actions")
    assert (out["spans"], len(out["not_read"]), out["actions"][0]["state"]) == ([], 1, "done")
    h.settings.users["sara"].groups.clear()
    out = run(session(h), "list_actions")
    assert (out["spans"], out["actions"], out["left_out"]) == ([], [], 1)


def test_only_the_newest_written_rows_are_read_again(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    _, clock = connect(h, monkeypatch)
    for i in range(MAX_WRITTEN_ROWS + 2):
        clock.move(seconds=1)
        s = session(h)
        cells = [{"column": "item", "text": f"sand {'x' * i}"}]
        action = run(s, "write_sheet", sheet="register", cells=cells)["action"]["id"]
        assert h.egress.decide(h.settings.users["sara"], action, True).status == OK
    out = run(session(h), "list_actions")
    assert [x["row"] for x in out["spans"]] == list(range(6, 6 + MAX_WRITTEN_ROWS))
    assert out["not_read"] == ["2 older row(s): read them with read_sheet"]


def test_a_number_no_sheet_can_hold_is_refused(deployment, monkeypatch):
    _, services, s = ready(deployment, monkeypatch)
    for value in (10**400, float("inf")):
        out = run(s, "write_sheet", sheet="register", cells=[{"column": "amount", "number": value}])
        assert out["status"] == INVALID
    assert services.writes == 0


def test_a_written_cell_is_read_again_only_for_a_user_of_the_sheet(deployment, monkeypatch):
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    sara = h.settings.users["sara"]
    assert [s.value for s in h.sheets.now(sara, "register", 2, ["amount"])] == [4500]
    sara.groups.clear()
    with pytest.raises(Refusal, match="not an allowed sheet"):
        h.sheets.now(sara, "register", 2, ["amount"])


def test_a_cell_written_before_the_sheet_was_rearranged_is_no_source(deployment, monkeypatch):
    """The column it was written to holds something else now: citing that as the amount would be a wrong figure."""
    h, model, _ = make_harness(deployment, [])
    services, _ = connect(h, monkeypatch)
    sara = h.settings.users["sara"]
    s = session(h)
    s.question = "Set steel to 5000"
    action = run(s, "write_sheet", sheet="register", row=2, cells=[{"column": "amount", "number": 5000}])
    assert h.egress.decide(sara, action["action"]["id"], True).status == OK
    for row, new in zip(services.grid, ("count", 12, 7), strict=True):
        row.insert(1, new)
    out = run(session(h), "list_actions")
    assert out["spans"] == []
    assert "the header of sheet register" in out["not_read"][0]
    model.script += [SCOPE_OK, [("list_actions", {})], "Steel is 12 [[src:register!2:amount]]."]
    assert h.ask(sara, "What is steel?", "c1").answer == "Steel is [figure removed]."


@pytest.mark.parametrize("source", ["src:nowhere", "calc:c_1", "memory:mem_1", "the budget"])
def test_a_number_the_user_stated_does_not_carry_a_source_that_verifies_nothing(deployment, monkeypatch, source):
    _, services, s = ready(deployment, monkeypatch)
    s.question = "Set it to 5000"
    out = ask(s, {"column": "amount", "number": 5000, "source": source})
    assert (out["status"], "no verified source" in out["reason"], services.writes) == (DENIED, True, 0)
    assert ask(s, {"column": "amount", "number": 5000})["action"]["state"] == "waiting"
