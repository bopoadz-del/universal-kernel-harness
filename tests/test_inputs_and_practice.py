"""What 0.6.0 adds: a calculator takes a choice or a list, a kernel of practice holds no example, and a limit says
by how much it was passed.

Every test runs on two sets of data that have nothing in common.
"""

import json

import pytest
from fastapi.testclient import TestClient

from kharness import calculators
from kharness.api import create_app
from kharness.formulas import (
    MAX_EXPRESSION_CHARS,
    MAX_EXPRESSION_DEPTH,
    MAX_LIST_ITEMS,
    FormulaError,
    formula_from_draft,
    validate_expression,
)
from kharness.kernels import PRACTICE, WORKED, KernelError, kernel_from_draft, named_formulas
from kharness.state import to_v1

from .conftest import make_harness
from .test_calculators import OMAR, company, turn
from .test_end_to_end import SCOPE_OK, tool_results

CASES = {
    "spread": {
        "file": "calculators/spread.py",
        "function": "spread",
        "code": (
            "def spread(mode, parts):\n"
            "    sizes = [p['size'] * (p['share'] if mode == 'weighted' else 1) for p in parts]\n"
            "    return {'total': sum(sizes), 'largest': max(sizes, default=0)}\n"
        ),
        "inputs": [
            {"name": "mode", "choices": ["even", "weighted"]},
            {
                "name": "parts",
                "list_of": [
                    {"name": "size", "unit": "units", "min": 0},
                    {"name": "share", "unit": "ratio", "min": 0, "max": 1},
                ],
            },
        ],
        "results": {"total": "units", "largest": "units"},
        "at": {"mode": "weighted", "parts": [{"size": 10, "share": 0.5}, {"size": 40, "share": 0.25}]},
        "gives": {"total": 15, "largest": 10},
        "other": ({"mode": "even", "parts": [{"size": 3, "share": 1}, {"size": 9, "share": 0}]}, 12, 9),
        "choice": "mode",
        "list": "parts",
        "field": "share",
        "above": 1.5,
    },
    "trip": {
        "file": "calculators/routes/trip.py",
        "function": "trip",
        "code": (
            "def trip(direction, legs, pace):\n"
            "    slow = {'flat': 1, 'steep': 2}\n"
            "    hours = sum(leg['length'] * slow[leg['kind']] for leg in legs) / pace\n"
            "    return {'hours': hours if direction == 'out' else hours / 2,"
            " 'distance': sum(leg['length'] for leg in legs)}\n"
        ),
        "inputs": [
            {"name": "direction", "choices": ["out", "back"]},
            {
                "name": "legs",
                "list_of": [
                    {"name": "length", "unit": "km", "min": 0, "max": 1000},
                    {"name": "kind", "choices": ["flat", "steep"]},
                ],
            },
            {"name": "pace", "unit": "km/h", "min": 1, "max": 200},
        ],
        "results": {"hours": "h", "distance": "km"},
        "at": {
            "direction": "out",
            "legs": [{"length": 30, "kind": "flat"}, {"length": 10, "kind": "steep"}],
            "pace": 25,
        },
        "gives": {"hours": 2, "distance": 40},
        "other": ({"direction": "back", "legs": [{"length": 80, "kind": "flat"}], "pace": 20}, 2, 80),
        "choice": "direction",
        "list": "legs",
        "field": "length",
        "above": 1001,
    },
}


@pytest.fixture(params=sorted(CASES))
def case(request):
    return CASES[request.param]


def formula(case, result, **more):
    return {
        "name": result,
        "quantity": result,
        "unit": case["results"][result],
        "inputs": case["inputs"],
        "calculator": {"file": case["file"], "function": case["function"], "result": result},
        "tests": [{"inputs": case["at"], "expected": case["gives"][result], "tolerance": 0.005}],
    } | more


def shipped(tmp_path, case):
    return company(tmp_path, {case["file"]: case["code"]}, [formula(case, r) for r in case["results"]])


def given(case, values):
    """Inputs as a model gives them in a call: {value, unit} for a number, {value} for a choice or a list."""

    def one(spec, v):
        if "choices" in spec:
            return {"value": v}
        if "list_of" in spec:
            fields = {f["name"]: f for f in spec["list_of"]}
            return {"value": [{k: one(fields[k], x) for k, x in item.items()} for item in v]}
        return {"value": v, "unit": spec["unit"]}

    specs = {i["name"]: i for i in case["inputs"]}
    return {name: one(specs[name], v) for name, v in values.items()}


def upload(h, body, publish=True):
    files = [("files", ("k.json", json.dumps(body).encode()))]
    data = {"publish": "true"} if publish else {}
    return TestClient(create_app(h)).post("/api/admin/knowledge", headers=OMAR, files=files, data=data).json()


# ---------- a calculator takes a choice and a list ----------
def test_a_choice_and_a_list_reach_the_calculator_and_stay_on_the_record(tmp_path, case):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    first, second = case["results"]
    values, one, two = case["other"]
    index = {f["name"].split(".")[-1]: f for f in h.registry.index("sara")}
    shown = {i["name"]: i for i in index[first]["inputs"]}
    assert shown[case["choice"]] == {"name": case["choice"], "choices": case["inputs"][0]["choices"]}
    assert [f["name"] for f in shown[case["list"]]["list_of"]] == [f["name"] for f in case["inputs"][1]["list_of"]]
    sent = given(case, values)
    call = ("call_formula", {"name": f"enterprise.{first}", "inputs": sent})
    r, seen = turn(h, [call], lambda seen: f"It gives {one:g} [[calc:{seen[-1]['call_id']}]].")
    assert r.removed == [] and not r.declined and f"{one:g} [1]" in r.answer
    assert seen[-1]["output"] == pytest.approx(one)
    assert r.sources[0]["inputs"] == sent  # the source shown for the tag carries the choice and the list
    assert h.audit.tail(1)[0]["record"]["formula_calls"][0]["inputs"] == sent
    assert h.registry.call(f"enterprise.{second}", sent, "sara").output == pytest.approx(two)


def test_a_wrong_choice_or_list_item_is_refused_before_the_child_starts(tmp_path, case, monkeypatch):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    started = []
    real = calculators._exchange
    monkeypatch.setattr(calculators, "_exchange", lambda *a, **k: started.append(1) or real(*a, **k))
    first = next(iter(case["results"]))
    values, _, _ = case["other"]
    good = given(case, values)
    choice, items, field = case["choice"], case["list"], case["field"]

    def item(change):
        return good | {items: {"value": [good[items]["value"][0] | change]}}

    wrong = {
        f"input {choice}='sideways' is not one of its choices": good | {choice: {"value": "sideways"}},
        f"input {choice}=7 is not one of its choices": good | {choice: {"value": 7}},
        f"input {choice} must be given as {{value}}": good | {choice: {"value": "x", "unit": "m"}},
        f"input {items}[1].{field} has unit 'furlong'": item({field: {"value": 1, "unit": "furlong"}}),
        f"input {items}[1].{field}={case['above']} is above its allowed maximum": item(
            {field: good[items]["value"][0][field] | {"value": case["above"]}}
        ),
        f"input {items}[1].{field} must be a number": item({field: good[items]["value"][0][field] | {"value": "9"}}),
        f"unexpected fields of {items}[1] ['more']": item({"more": {"value": 1, "unit": "m"}}),
        f"input {items}[1].{field} must be given as": item({field: 3}),
        f"input {items} must be a list": good | {items: {"value": "all of them"}},
        f"input {items} has {MAX_LIST_ITEMS + 1} items": good
        | {items: {"value": good[items]["value"][:1] * (MAX_LIST_ITEMS + 1)}},
    }
    for message, inputs in wrong.items():
        with pytest.raises(FormulaError) as refused:
            h.registry.call(f"enterprise.{first}", inputs, "sara")
        assert message in str(refused.value), (message, str(refused.value))
    missing = good | {items: {"value": [{k: v for k, v in good[items]["value"][0].items() if k != field}]}}
    with pytest.raises(FormulaError, match=rf"missing fields of {items}\[1\] \['{field}'\]"):
        h.registry.call(f"enterprise.{first}", missing, "sara")
    assert started == []
    r, seen = turn(h, [("call_formula", {"name": f"enterprise.{first}", "inputs": wrong.popitem()[1]})])
    assert "error" in seen[-1] and not r.sources  # the model is told, and the turn goes on
    assert started == []
    assert h.registry.call(f"enterprise.{first}", good, "sara").output is not None and started == [1]


def test_it_survives_a_restart_and_the_export_loads_back_unchanged(tmp_path, case):
    d = shipped(tmp_path, case)
    h, _, _ = make_harness(d, [])
    out = TestClient(create_app(h)).get("/api/admin/knowledge/export", headers=OMAR).json()["formulas"]
    assert [i for f in out for i in f["inputs"]] == case["inputs"] * 2  # as it was written, nothing added
    again, _, _ = make_harness(d, [])
    values, one, _ = case["other"]
    first = next(iter(case["results"]))
    assert again.registry.call(f"enterprise.{first}", given(case, values), "sara").output == pytest.approx(one)
    assert {i["change"] for i in upload(again, {"formulas": out})["items"]} == {"unchanged"}
    with pytest.raises(Exception, match="runs a calculator"):
        to_v1("formulas", again.registry.dump())


def test_a_kernel_example_runs_a_calculator_on_a_choice_and_a_list(tmp_path, case):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    first = next(iter(case["results"]))
    values, one, _ = case["other"]
    method = {
        "name": "own_method",
        "purpose": "the company's own method",
        "when_to_use": "whenever it is asked for",
        "steps": [f"call enterprise.{first}"],
        "examples": [{"formula": f"enterprise.{first}", "inputs": values, "expected": one}],
    }
    as_called = method | {
        "name": "as_called",
        "examples": [{"formula": f"enterprise.{first}", "inputs": given(case, values), "expected": one}],
    }
    wrong = method | {"name": "wrong", "examples": [method["examples"][0] | {"expected": one + 1}]}
    assert upload(h, {"kernels": [wrong]})["published"] is False
    assert upload(h, {"kernels": [method, as_called]})["published"] is True
    assert {k["name"]: k["kind"] for k in h.kernels.index("sara")} == {"own_method": WORKED, "as_called": WORKED}


def test_an_expression_takes_numbers_only(tmp_path, case):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    for other in case["inputs"][:2]:
        draft = {
            "name": "plain",
            "quantity": "plain",
            "unit": "units",
            "inputs": [{"name": "n", "unit": "units"}, other],
            "expression": "n * 2",
            "tests": [{"inputs": {"n": 1}, "expected": 2}],
        }
        with pytest.raises(FormulaError, match=rf"an expression takes numbers only: \['{other['name']}'\]"):
            formula_from_draft(draft, "enterprise", "omar")
        answer = upload(h, {"formulas": [draft]})
        assert answer["published"] is False and "numbers only" in json.dumps(answer)
        r = TestClient(create_app(h)).post("/api/admin/formulas", headers=OMAR, json=draft)
        assert r.status_code in (400, 422) and "numbers only" in r.text
    assert not [f for f in h.registry.index("sara") if f["name"].endswith("plain")]


def test_an_input_is_one_kind_and_a_test_gives_it_that_kind(case):
    first = next(iter(case["results"]))
    good = formula(case, first)
    choice, items = case["inputs"][0], case["inputs"][1]
    assert formula_from_draft(good, "enterprise", "omar").inputs[0].choices == choice["choices"]
    broken = {
        "give a unit, or choices, or list_of": [choice | {"unit": "m"}, items],
        "a choice is given twice": [choice | {"choices": [choice["choices"][0]] * 2}, items],
        "only a number has a min and a max": [choice | {"min": 0}, items],
        "a field of its items is named twice": [choice, items | {"list_of": items["list_of"][:1] * 2}],
        "list_of": [choice, items | {"list_of": []}],
        "Extra inputs": [choice, items | {"list_of": [items["list_of"][0] | {"list_of": items["list_of"]}]}],
    }
    for message, inputs in broken.items():
        with pytest.raises(FormulaError) as refused:
            formula_from_draft(good | {"inputs": inputs + case["inputs"][2:]}, "enterprise", "omar")
        assert message in str(refused.value), (message, str(refused.value))
    as_number = good | {"tests": [{"inputs": case["at"] | {choice["name"]: 3}, "expected": 1}]}
    with pytest.raises(FormulaError, match=f"test 1: input {choice['name']} is a choice"):
        formula_from_draft(as_number, "enterprise", "omar")
    as_text = good | {"tests": [{"inputs": case["at"] | {items["name"]: "many"}, "expected": 1}]}
    with pytest.raises(FormulaError, match=f"test 1: input {items['name']} is a list"):
        formula_from_draft(as_text, "enterprise", "omar")


def test_a_test_with_a_choice_outside_the_list_stops_the_load(tmp_path, case):
    first = next(iter(case["results"]))
    bad = formula(case, first, tests=[{"inputs": case["at"] | {case["choice"]: "sideways"}, "expected": 1}])
    d = company(tmp_path, {case["file"]: case["code"]}, [bad])
    with pytest.raises(Exception, match=rf"{first}.*is not one of its choices"):
        make_harness(d, [])


# ---------- a limit says by how much it was passed ----------
@pytest.mark.parametrize("over", [1, 2868])
def test_a_long_expression_says_which_limit_and_by_how_much(deployment, over):
    long = "max(" + ",".join(["1"] * 998) + ")" + " " * over
    message = (
        f"expression is longer than {MAX_EXPRESSION_CHARS} characters: it has {MAX_EXPRESSION_CHARS + over}, "
        f"{over} over the limit; a formula past the limit is written as a calculator"
    )
    with pytest.raises(FormulaError) as refused:
        validate_expression(long)
    assert str(refused.value) == message
    draft = {
        "name": "long",
        "quantity": "long",
        "unit": "count",
        "inputs": [],
        "expression": long,
        "tests": [{"inputs": {}, "expected": 1}],
    }
    h, _, _ = make_harness(deployment, [])
    answer = upload(h, {"formulas": [draft]})
    assert answer["published"] is False and message in json.dumps(answer)
    validate_expression(long.strip())  # the limit itself is where it was


@pytest.mark.parametrize("over", [1, 60])
def test_a_deep_expression_says_which_limit_and_by_how_much(over):
    levels = MAX_EXPRESSION_DEPTH + over
    with pytest.raises(FormulaError) as refused:
        validate_expression("(" * levels + "x" + ")" * levels)
    assert f"nests deeper than {MAX_EXPRESSION_DEPTH} levels: it has {levels}, {over} over the limit" in str(
        refused.value
    )
    assert "written as a calculator" in str(refused.value)


# ---------- a kernel of practice ----------
PRACTICES = {
    "which_source_wins": {
        "purpose": "Which of two sources is taken when they differ",
        "when_to_use": "two files give one figure differently",
        "steps": [
            "Take the signed copy over the draft.",
            "Give the total of the signed copy and say the draft differs.",
            "Never guess a figure neither holds.",
        ],
        "formula": {"name": "net_total", "word": "total", "expression": "a - b"},
    },
    "handing_over": {
        "purpose": "How a finished job is handed over",
        "when_to_use": "a job is finished and someone takes it on",
        "steps": [
            "List what is done and what is open.",
            "State the margin left, in days, from the plan.",
            "Name who decides what stays open.",
        ],
        "formula": {"name": "days_left", "word": "margin", "expression": "a / b"},
    },
}


@pytest.fixture(params=sorted(PRACTICES))
def practice(request):
    p = PRACTICES[request.param]
    return {"name": request.param, **{k: p[k] for k in ("purpose", "when_to_use", "steps")}}, p["formula"]


def number_formula(name, expression):
    return {
        "name": name,
        "quantity": name,
        "unit": "units",
        "inputs": [{"name": "a", "unit": "units"}, {"name": "b", "unit": "units", "min": 1}],
        "expression": expression,
        "tests": [{"inputs": {"a": 8, "b": 2}, "expected": 8 - 2 if "-" in expression else 4}],
    }


def test_a_kernel_of_practice_loads_without_an_example_and_says_its_kind(deployment, practice):
    kernel, f = practice
    h, _, _ = make_harness(deployment, [])
    # a formula whose short name is an ordinary word the steps use, and one they never write
    words = [number_formula(f["word"], f["expression"]), number_formula(f["name"], f["expression"])]
    assert upload(h, {"formulas": words})["published"] is True
    for body in (kernel, kernel | {"examples": []}):
        answer = upload(h, {"kernels": [body | {"layer": "enterprise"}]})
        assert answer["published"] is True, answer
    listed = {k["name"]: k for k in h.kernels.index("sara")}
    assert listed[kernel["name"]]["kind"] == PRACTICE
    assert {k["kind"] for k in listed.values()} == {PRACTICE, WORKED}  # beside the worked kernels shipped
    read = []

    def answer(msgs):
        read.extend(tool_results(msgs, "load_kernel"))
        return "It is done as the company does it."

    h.router.adapters["cloud"].script[:] = [SCOPE_OK, [("load_kernel", {"name": kernel["name"]})], answer]
    r = h.ask(h.settings.users["sara"], "How is it done here?", "c1")
    loaded = read[-1]
    assert (loaded["kind"], loaded["examples"], loaded["steps"]) == (PRACTICE, [], kernel["steps"])
    assert "gives no figure" in loaded["how_to_read"] and not r.declined
    out = TestClient(create_app(h)).get("/api/admin/knowledge/export", headers=OMAR).json()
    mine = [k for k in out["kernels"] if k["name"] == kernel["name"]]
    assert mine[0]["examples"] == [] and upload(h, {"kernels": mine})["items"][0]["change"] == "unchanged"
    again, _, _ = make_harness(deployment, [])
    assert again.kernels.load(kernel["name"], "sara").approved  # read again at the next start
    assert any(k["name"] == kernel["name"] and k["examples"] == [] for k in to_v1("kernels", again.kernels.dump()))


def test_a_practice_that_names_a_formula_needs_a_running_example_of_it(deployment, practice):
    kernel, f = practice
    h, _, _ = make_harness(deployment, [])
    assert upload(h, {"formulas": [number_formula(f["name"], f["expression"])]})["published"] is True
    name = f["name"]
    for written in (f"enterprise.{name}", name, f"`{name}`", f"{name}(a, b)"):
        named = kernel | {"layer": "enterprise", "steps": [*kernel["steps"], f"Then work it out with {written}."]}
        answer = upload(h, {"kernels": [named]})
        assert answer["published"] is False, written
        said = json.dumps(answer)
        assert f"step 4 names the formula enterprise.{name}: the kernel needs a worked example of it" in said
        expected = 6 if "-" in f["expression"] else 4
        with_example = named | {
            "examples": [{"formula": f"enterprise.{name}", "inputs": {"a": 8, "b": 2}, "expected": expected}]
        }
        assert upload(h, {"kernels": [with_example]})["published"] is True
        assert upload(h, {"kernels": [named]})["published"] is False  # and not by taking the example out again
    draft = kernel_from_draft({k: v for k, v in named.items() if k != "layer"}, "enterprise", "omar", None)
    with pytest.raises(KernelError, match="a kernel of practice names no formula"):
        h.kernels.propose(draft)


def test_a_formula_published_later_stops_a_practice_that_names_it(deployment, practice):
    kernel, f = practice
    h, _, _ = make_harness(deployment, [])
    steps = [*kernel["steps"], f"Then work it out with {f['name']}."]
    assert upload(h, {"kernels": [kernel | {"layer": "enterprise", "steps": steps}]})["published"] is True
    other = upload(h, {"formulas": [number_formula("unrelated_" + f["word"], f["expression"])]})
    assert other["published"] is True and other["kernels_flagged"] == []
    assert h.kernels.load(kernel["name"], "sara").approved
    tried = upload(h, {"formulas": [number_formula(f["name"], f["expression"])]}, publish=False)
    assert [k["name"] for k in tried["kernels_flagged"]] == [kernel["name"]]  # said before anything is published
    assert upload(h, {"formulas": [number_formula(f["name"], f["expression"])]})["published"] is True
    assert kernel["name"] not in {k["name"] for k in h.kernels.index("sara")}
    flagged = h.kernels.find(("enterprise", None, kernel["name"]))
    assert flagged.status == "flagged" and f"names the formula enterprise.{f['name']}" in flagged.flag_note


def test_a_model_may_draft_a_practice_and_the_user_approves_it(deployment, practice):
    kernel, _ = practice
    h, _, _ = make_harness(deployment, [])
    h.router.adapters["cloud"].script[:] = [
        SCOPE_OK,
        [("propose_kernel", kernel)],
        "A draft of it waits for your approval.",
    ]
    h.ask(h.settings.users["sara"], "Keep how this is done.", "c1")
    draft = h.kernels.find(("user", "sara", kernel["name"]))
    assert draft.status == "draft" and draft.kind == PRACTICE
    assert h.kernels.approve("user", kernel["name"], "sara", "sara").approved
    assert kernel["name"] in {k["name"] for k in h.kernels.index("sara")}
    assert kernel["name"] not in {k["name"] for k in h.kernels.index("omar")}


def test_what_counts_as_naming_a_formula(practice):
    kernel, f = practice

    class F:
        def __init__(self, name):
            self.name, self.qualified = name, f"enterprise.{name}"

    known = [F(f["name"]), F(f["word"])]
    assert named_formulas(kernel["steps"], known) == {}  # the word stands in a sentence and names nothing
    full = f"enterprise.{f['word']}"
    assert named_formulas([f"use {full}."], known) == {full: 1}
    assert named_formulas(["nothing here", f"use `{f['word']}`"], known) == {full: 2}
    assert named_formulas([f"{f['word']} (a, b)"], known) == {full: 1}
    assert named_formulas([f"x{f['name']}", f"{f['name']}s"], known) == {}  # part of another word is not the name
    assert named_formulas([f"{f['name']}, then {f['name']}", f["name"]], known) == {f"enterprise.{f['name']}": 1}
