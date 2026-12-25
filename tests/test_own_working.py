"""The model's own working and its assumptions, in the loop: what they accept, what they rest on, where they may go."""

import json

import pytest

from kharness.contract import DENIED, OK
from kharness.orchestrator import CORRECTION, FINAL_NUDGE, HOW_TO_READ_A_KERNEL, STANDING_RULES, Budgets

from .conftest import make_harness
from .services import connect
from .test_conformance import MARGIN, READ, REVENUE, call, returned
from .test_doors_contract import run, session
from .test_end_to_end import FID, SCOPE_OK

COST = REVENUE.replace("!C2", "!D2")


@pytest.fixture
def s(deployment, monkeypatch):
    """A session that has read North's row, with messages and a sheet connected."""
    h, _, _ = make_harness(deployment, [])
    connect(h, monkeypatch)
    s = session(h)
    s.sandbox.read_rows(FID)
    return s


def given(value, source=None, unit="USD"):
    return {"value": value, "unit": unit} | ({"source": source} if source else {})


def work(s, expression, unit="USD", **inputs):
    return run(s, "work_out", expression=expression, inputs=inputs, unit=unit)


def assume(s, value=5, what="usual waste", unit="%", reason="common practice"):
    return run(s, "assume", what=what, value=value, unit=unit, reason=reason)


# ---------- what an input needs ----------
@pytest.mark.parametrize(
    ("raw", "says"),
    [
        (given(1200001, f"src:{REVENUE}"), "does not match its source value 1200000"),
        (given(900000, f"src:{REVENUE}"), "does not match its source value 1200000"),
        (given(7), "7 has no verified source: no source"),
        (given(7, "src:nowhere"), "source not verified"),
        (given(7, "own:own_1"), "source not verified"),
        (given(7, "assume:assume_1"), "source not verified"),
        (given(7, "memory:mem_1"), "source not verified"),
        (given(7, "trust me"), "no source"),
        (given("7"), "value must be a number"),
        (given(True), "value must be a number"),
        ({"value": 40}, "{value, unit, source}"),
        ({"value": 40, "unit": "m", "note": "x"}, "{value, unit, source}"),
        (40, "{value, unit, source}"),
        (given(40, unit=3), "must be texts"),
        ({"value": 40, "unit": "m", "source": 3}, "must be texts"),
    ],
)
def test_an_input_that_does_not_verify_goes_back_to_the_model_with_the_reason(s, raw, says):
    s.question = "We need 40 units"
    out = work(s, "a * 2", a=raw)
    assert says in out["error"]
    assert out["error"].startswith("input a")
    assert (s.trace[-1]["ok"], s.call_records) == (False, {})


@pytest.mark.parametrize(("question", "value"), [("We need 40 units", 40), ("Is it 7.5 percent?", 7.5)])
def test_a_figure_the_question_states_needs_no_source(s, question, value):
    s.question = question
    out = work(s, "a * 2", a=given(value))
    assert (out["output"], out["rests_on"]) == (value * 2, "question")


# ---------- what the result rests on ----------
def test_it_rests_on_the_weakest_of_its_inputs(s):
    s.question = "Take 40 USD, not 50 USD"
    s.shown = [s.question]
    calc = run(s, "call_formula", name="enterprise.net_margin", inputs=MARGIN)["call_id"]
    choice = {"subject": "price", "chosen": "40 USD", "chosen_source": "the user"}
    choice["over"] = [{"value": "50 USD", "source": "the user"}]
    note = run(s, "save_note", scope="chat", type="user_choice", content=choice)["note"]["id"]
    read, formula = given(1200000, f"src:{REVENUE}"), given(0.25, f"calc:{calc}", "ratio")
    asked, kept = given(40), given(40, f"note:{note}")
    assert work(s, "a + b", a=asked, b=read)["rests_on"] == "src"
    assert work(s, "a + b", a=read, b=kept)["rests_on"] == "note"
    assert work(s, "a * b", a=formula, b=read)["rests_on"] == "calc"
    own = work(s, "a * b", a=read, b=formula)
    assert own["output"] == 300000
    assert work(s, "a + b", a=given(300000, f"own:{own['id']}"), b=formula)["rests_on"] == "own"


@pytest.mark.parametrize("rate", [5, 12])
def test_own_working_feeds_the_next_and_an_assumption_stays_one(s, rate):
    ref = assume(s, rate)["id"]
    first = work(s, "a * r / 100", a=given(1200000, f"src:{REVENUE}"), r=given(rate, f"assume:{ref}", "%"))
    assert (first["output"], first["rests_on"]) == (12000 * rate, "assume")
    second = work(s, "a + b", a=given(first["output"], f"own:{first['id']}"), b=given(900000, f"src:{COST}"))
    assert (second["output"], second["rests_on"]) == (12000 * rate + 900000, "assume")


# ---------- assumptions ----------
@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"what": " "}, "say what is assumed, and why"),
        ({"reason": ""}, "say what is assumed, and why"),
        ({"value": 1e19}, "finite number"),
        ({"value": float("nan")}, "finite number"),
        ({"value": True}, "must be a JSON number"),
    ],
)
def test_an_assumption_says_what_and_why_and_is_a_number(s, changes, says):
    assert says in assume(s, **changes)["error"]
    assert s.assumptions == {}


# ---------- what leaves the chat ----------
def send(s, text):
    return run(s, "send_message", to="crew", text=text)


def write(s, number, source):
    cell = {"column": "amount", "number": number, "source": source}
    return run(s, "write_sheet", sheet="register", cells=[cell])


@pytest.mark.parametrize("factor", [2, 3])
def test_own_working_may_leave_the_chat(s, factor):
    s.question = f"Take {factor} times North's revenue"
    out = work(s, "a * f", a=given(1200000, f"src:{REVENUE}"), f=given(factor))
    assert send(s, f"It is {out['output']:.0f} [[own:{out['id']}]] USD.")["status"] == OK
    written = write(s, out["output"], f"own:{out['id']}")
    assert written["action"]["shown"]["changes"][0]["after"] == 1200000 * factor


@pytest.mark.parametrize("rate", [5, 12])
def test_an_assumed_figure_may_not_nor_what_was_worked_out_from_it(s, rate):
    ref = assume(s, rate)["id"]
    out = work(s, "a * r / 100", a=given(1200000, f"src:{REVENUE}"), r=given(rate, f"assume:{ref}", "%"))
    for refused in (
        send(s, f"Allow {rate}% [[assume:{ref}]]."),
        send(s, f"Allow {out['output']:.0f} [[own:{out['id']}]] USD."),
        write(s, rate, f"assume:{ref}"),
        write(s, out["output"], f"own:{out['id']}"),
    ):
        assert refused["status"] == DENIED
        assert "an assumed figure cannot leave this chat" in refused["reason"]
        assert "action" not in refused


# ---------- the loop ----------
@pytest.mark.parametrize(("name", "inputs"), [("enterprise.nothing", {}), ("enterprise.net_margin", {"revenue": 5})])
def test_a_formula_that_fails_names_the_way_out(s, name, inputs):
    assert run(s, "call_formula", name=name, inputs=inputs)["use"] == "work_out"
    assert "use" not in run(s, "load_kernel", name=name)


@pytest.mark.parametrize("name", ["regional_margin", "HIDDEN"])
def test_a_kernel_comes_with_how_to_read_it(s, name):
    known = {k["name"] for k in s.h.kernels.index(s.user_id)}
    out = run(s, "load_kernel", name=name)
    assert ("how_to_read" in out) == (name in known)
    if name in known:
        assert out["how_to_read"] == HOW_TO_READ_A_KERNEL and out["steps"]


@pytest.mark.parametrize(("divide", "unit", "shown"), [(1000, "thousand USD", "1,200"), (3.75, "SAR", "320,000")])
def test_a_question_no_formula_covers_is_answered_with_the_label(deployment, divide, unit, shown):
    """The first try gives a wrong input; the reason goes back to the model, which corrects it and answers."""

    def try_with(value):
        inputs = {"revenue": given(value, f"src:{REVENUE}"), "divide": given(divide)}
        return call("work_out", expression="revenue / divide", inputs=inputs, unit=unit)

    def answer(messages):
        return f"North's revenue is {shown} [[own:{returned(messages, 'work_out')['id']}]]."

    script = [SCOPE_OK, READ, try_with(1300000), try_with(1200000), answer]
    h, model, _ = make_harness(deployment, script)
    r = h.ask(h.settings.users["sara"], f"What is North's revenue divided by {divide}?", "c1")
    assert (r.answer, r.removed) == (f"North's revenue is {shown} [1] (own working).", [])
    assert "does not match" in json.loads(r.trace[1]["result"])["error"]
    assert model.script == []
    (made,) = h.audit.tail(1)[0]["record"]["formula_calls"]
    assert (made["expression"], made["rests_on"]) == ("revenue / divide", "src")
    assert h.registry.find("user.sara.own_working") is None


@pytest.mark.parametrize(("rate", "reason"), [(5, "common practice"), (7, "a rule of thumb")])
def test_an_untagged_figure_goes_back_and_comes_again_as_an_assumption(deployment, rate, reason):
    script = [
        SCOPE_OK,
        f"The usual allowance is {rate}%.",
        call("assume", what="usual waste", value=rate, unit="%", reason=reason),
        lambda m: f"The usual allowance is {rate}% [[assume:{returned(m, 'assume')['id']}]].",
    ]
    h, _, _ = make_harness(deployment, script, budgets=Budgets())
    r = h.ask(h.settings.users["sara"], "What is the usual allowance?", "c1")
    assert (r.answer, r.removed) == (f"The usual allowance is {rate}% [1] (assumed).", [])
    ((ref, kept),) = h.audit.tail(1)[0]["record"]["assumptions"].items()
    assert r.sources == [{"n": 1, "kind": "assumption", "id": ref, **kept}]
    assert (kept["value"], kept["reason"]) == (rate, reason)


@pytest.mark.parametrize("way", ["work_out", "assume"])
def test_the_model_is_told_of_both_ways_wherever_it_is_told_to_give_a_source(way):
    for text in (STANDING_RULES, CORRECTION, FINAL_NUDGE):
        assert way in text
