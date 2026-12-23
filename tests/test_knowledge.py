"""A company loads its own formulas and kernels at run time: checked first, published whole or not at all."""

import json
import os
import re
import threading

import pytest

from kharness import knowledge
from kharness.config import read_config
from kharness.formulas import FormulaError, FormulaRegistry, by_dependency
from kharness.harness import SeedError
from kharness.kernels import KernelError, KernelStore

from .conftest import make_harness
from .test_api import DRAFT, OMAR, SARA, client

INPUTS = [{"name": "x", "unit": "n"}]


def formula(name, expression, at_one, **more):
    tests = [{"inputs": {"x": 1}, "expected": at_one}]
    body = {"name": name, "quantity": name, "unit": "n", "inputs": INPUTS, "expression": expression, "tests": tests}
    return body | more


def kernel(name, calls, at_one, **more):
    examples = [{"formula": f"enterprise.{calls}", "inputs": {"x": 1}, "expected": at_one}]
    steps = [f"call enterprise.{calls}"]
    return {
        "name": name,
        "purpose": f"the {name}",
        "when_to_use": "always",
        "steps": steps,
        "examples": examples,
    } | more


OUTER = formula("outer", "enterprise.inner(x=x) + 1", 3)
INNER = formula("inner", "x * 2", 2)
JOB = kernel("job", "outer", 3)


def load(c, *docs, publish=True, who=OMAR):
    files = [
        ("files", (f"f{n}.json", d if isinstance(d, bytes) else json.dumps(d).encode())) for n, d in enumerate(docs)
    ]
    return c.post("/api/admin/knowledge", headers=who, files=files, data={"publish": str(publish).lower()})


def by_name(result):
    return {i["name"]: i["error"] or (i["change"], i["version"]) for i in result.json()["items"]}


def state(h):
    formulas = {f.qualified: (f.version, f.status, f.expression) for f in h.registry.all()}
    return formulas, {(k.layer, k.name): (k.version, k.status, k.approved) for k in h.kernels.all()}


def test_a_check_changes_nothing_and_a_publish_puts_everything_in_use(deployment):
    c, h, _ = client(deployment)
    before = state(h)
    doc = {"formulas": [OUTER, INNER], "kernels": [JOB]}  # outer comes first though it needs inner
    r = load(c, doc, publish=False)
    want = {"inner": ("new", 1), "outer": ("new", 1), "job": ("new", 1)}
    assert r.status_code == 200 and by_name(r) == want and r.json()["published"] is False and state(h) == before
    r = load(c, doc)
    assert by_name(r) == want and r.json()["published"] is True and r.json()["errors"] == 0
    for x in (h, make_harness(deployment, [])[0]):  # at once, and after a restart
        assert x.registry.call("enterprise.outer", {"x": {"value": 5, "unit": "n"}}, "sara").output == 11
        assert x.kernels.load("job", "sara").steps == JOB["steps"]
    done = next(e for e in h.audit.tail(5) if e["kind"] == "knowledge_published")["record"]
    assert done["published"] == ["formula inner@1", "formula outer@1", "kernel job@1"] and done["user"] == "omar"
    again = load(c, [OUTER], [INNER, JOB])  # the same things in other files: nothing gets a new version
    assert by_name(again) == {"inner": ("unchanged", 1), "outer": ("unchanged", 1), "job": ("unchanged", 1)}


@pytest.mark.parametrize(
    ("doc", "name", "why"),
    [
        (formula("inner", "x * 2", 9), "inner", "expected 9, got 2"),
        (formula("inner", "x * 2", 2, tests=[]), "inner", "field tests"),
        (formula("inner", "__import__(x)", 2), "inner", "unknown function"),
        (formula("inner", "x * 2", 2, namespace="user.sara"), "inner", "only enterprise formulas"),
        (kernel("job", "missing", 3), "job", "no formula named 'enterprise.missing'"),
        (kernel("job", "net_margin", 3), "job", "missing inputs"),
        (kernel("job", "net_margin", 3, layer="user"), "job", "layer must be one of"),
        ({"name": "odd"}, "odd", "this has neither"),
        (INNER | {"steps": ["x"]}, "inner", "this has both"),
        ([5], "entry 1", "this has neither"),
        (
            formula("inner", "x * 2", 2, inputs=[{"name": "x", "unit": "n", "max": float("inf")}]),
            "inner",
            "finite number",
        ),
        (formula("inner", "x * 2", float("nan")), "inner", "finite number"),
        (formula("inner", "x * 2", 10**400), "inner", "finite number"),
        (kernel("job", "net_margin", float("-inf")), "job", "finite number"),
        (
            kernel(
                "job", "net_margin", 1, examples=[{"formula": "enterprise.x", "inputs": {"x": 10**400}, "expected": 1}]
            ),
            "job",
            "finite number",
        ),
        (json.dumps({"name": "\ud800"}).encode(), "f1.json", "not UTF-8"),
        ([], "f1.json", "holds no formula and no kernel"),
        ({"formulas": {}}, "f1.json", "must be lists"),
        ({"formulas": [], "rules": []}, "f1.json", "unknown keys ['rules']"),
        ("text", "f1.json", "expected a list"),
        (b"{broken", "f1.json", "not a JSON file"),
        (b"[" * 100_000, "f1.json", "not a JSON file"),
        ("é".encode("latin-1"), "f1.json", "not UTF-8"),
    ],
)
def test_one_error_anywhere_and_nothing_is_published(deployment, doc, name, why):
    c, h, _ = client(deployment)
    before = state(h)
    r = load(c, [formula("fine", "x + 1", 2)], doc)
    assert r.status_code == 200 and r.json()["published"] is False and r.json()["errors"] == 1
    assert why in by_name(r)[name] and by_name(r)["fine"] == ("new", 1)
    assert state(h) == before and state(make_harness(deployment, [])[0]) == before
    assert "knowledge_published" not in {e["kind"] for e in h.audit.tail(10)}


@pytest.mark.parametrize(
    "change",
    [
        {"quantity": "other"},
        {"unit": "kg"},
        {"inputs": [{"name": "x", "unit": "n", "min": 0}]},
        {"expression": "x + x"},
        {"tests": [{"inputs": {"x": 2}, "expected": 4}]},
        {"source": "Policy 3"},
    ],
)
def test_a_change_to_any_part_of_a_formula_is_published(deployment, change):
    c, h, _ = client(deployment)
    load(c, INNER)
    assert by_name(load(c, INNER | change)) == {"inner": ("changed", 2)}
    f = h.registry.get("enterprise.inner")
    assert by_name(load(c, INNER | change)) == {"inner": ("unchanged", 2)} and f.version == 2


@pytest.mark.parametrize(
    "change",
    [
        {"purpose": "another"},
        {"when_to_use": "sometimes"},
        {"steps": ["first look", "call enterprise.inner"]},
        {"examples": [{"formula": "enterprise.inner", "inputs": {"x": 3}, "expected": 6}]},
        {"source": "Manual 5"},
    ],
)
def test_a_change_to_any_part_of_a_kernel_is_published(deployment, change):
    c, h, _ = client(deployment)
    job = kernel("job", "inner", 2)
    load(c, [INNER, job])
    assert by_name(load(c, job | change)) == {"job": ("changed", 2)}
    got = h.kernels.load("job", "sara").to_dict()
    assert all(got[k] == v or k == "examples" for k, v in change.items()) and got["examples"][0]["expected"] in (2, 6)
    assert by_name(load(c, job | change)) == {"job": ("unchanged", 2)}


def test_the_same_name_twice_in_a_load_is_an_error(deployment):
    c, h, _ = client(deployment)
    r = load(c, [INNER, OUTER, JOB], [formula("inner", "x * 3", 3), kernel("job", "inner", 2)])
    errors = [(i["kind"], i["name"], i["error"]) for i in r.json()["items"] if i["error"]]
    twice = "given twice in this load (also in f0.json)"
    assert (
        errors == [("formula", "inner", twice), ("kernel", "job", twice)]
        and h.registry.find("enterprise.inner") is None
    )


def test_a_change_that_breaks_another_formula_needs_that_one_corrected_with_it(deployment, caplog):
    c, h, _ = client(deployment)
    load(c, [INNER, OUTER, JOB])
    tripled = formula("inner", "x * 3", 3)
    r = load(c, tripled)
    assert "expected 3, got 4" in by_name(r)["outer"] and r.json()["published"] is False
    assert "re-check" not in caplog.text  # trying it is not a fault of the service
    one = c.post("/api/admin/formulas", headers=OMAR, json=tripled)  # the older route keeps the same rule
    assert one.status_code == 400 and "outer" in one.json()["detail"]
    assert h.registry.get("enterprise.inner").version == 1
    r = load(c, [tripled, OUTER | {"tests": [{"inputs": {"x": 1}, "expected": 4}]}])
    assert by_name(r) == {"inner": ("changed", 2), "outer": ("changed", 2)}
    # the kernel's worked example still says 3: it is out of use until it is corrected too
    assert [(k["name"], k["layer"]) for k in r.json()["kernels_flagged"]] == [("job", "enterprise")]
    assert "job" not in {k.name for k in h.kernels.visible("sara")}
    flagged = next(e for e in h.audit.tail(5) if e["kind"] == "kernels_flagged")["record"]
    assert [k["name"] for k in flagged["kernels"]] == ["job"]
    r = load(c, kernel("job", "outer", 4))
    assert by_name(r) == {"job": ("changed", 2)} and h.kernels.load("job", "sara").flag_note == ""
    load(c, [formula("alone", "x", 1), kernel("alone_job", "alone", 1), kernel("job", "outer", 4)])
    h.kernels.find(("enterprise", None, "job")).status = "flagged"  # one that lost approval earlier
    load(c, formula("alone", "x * 9", 9))
    flagged = next(e for e in h.audit.tail(5) if e["kind"] == "kernels_flagged")["record"]
    assert [k["name"] for k in flagged["kernels"]] == ["alone_job"]
    assert make_harness(deployment, [])[0].registry.get("enterprise.outer").status == "active"


def test_a_formula_changed_to_need_a_newer_one_still_loads_after_a_restart(deployment):
    c, h, _ = client(deployment)
    load(c, formula("early", "x + 1", 2))
    load(c, formula("later", "x * 5", 5))
    load(c, formula("early", "enterprise.later(x=x) + 1", 6))
    again = make_harness(deployment, [])[0]
    assert state(again) == state(h) and again.registry.get("enterprise.early").version == 2


def test_a_shipped_formula_that_fails_its_own_test_stops_the_first_start(deployment):
    path = deployment / "formulas.json"
    path.write_text(json.dumps([formula("fine", "x", 1), formula("wrong", "x * 2", 9)]))
    with pytest.raises(SeedError, match="expected 9, got 2"):
        make_harness(deployment, [])


def approve_mine(h, *specs):
    sara = h.settings.users["sara"]
    for spec in specs:
        f = knowledge.FormulaSpec(**spec).build("user.sara", "sara")
        h.approve_formula_draft(sara, h.stage_formula("sara", f))


EACH = [{"name": "x", "unit": "each"}]


def test_a_users_formula_changed_to_need_their_newer_one_still_loads_after_a_restart(deployment):
    _, h, _ = client(deployment)
    approve_mine(h, formula("early", "x + 1", 2, inputs=EACH), formula("later", "x * 5", 5, inputs=EACH))
    approve_mine(h, formula("early", "user.sara.later(x=x) + 1", 6, inputs=EACH))
    assert make_harness(deployment, [])[0].registry.get("user.sara.early").status == "active"


def test_formulas_that_call_in_a_circle_are_refused(deployment):
    c, h, _ = client(deployment)
    load(c, [formula("a", "x", 1), formula("b", "enterprise.a(x=x)", 1)])
    # each passes its tests while both are there, but neither could be loaded first at the next start
    circle = [formula("a", "enterprise.b(x=x - 1) if x > 0 else 5", 5), formula("b", "enterprise.a(x=x)", 5)]
    r = load(c, circle)
    assert r.json()["published"] is False and "no formula named" in " ".join(i["error"] for i in r.json()["items"])
    assert h.registry.get("enterprise.a").expression == "x"


def test_a_saved_formula_that_no_longer_passes_is_suspended_and_shown_not_fatal(deployment):
    c, h, _ = client(deployment)
    load(c, [INNER, OUTER, JOB])
    path = h.state_dir / "formulas.json"  # as an older release could leave it
    saved = json.loads(path.read_text())
    text = path.read_text().replace('"x * 2"', '"x * 3"')
    assert text != json.dumps(saved)
    path.write_text(text)
    c, h, _ = client(deployment)
    s = c.get("/api/admin/status", headers=OMAR).json()
    assert {f["name"] for f in s["suspended_formulas"]} == {"enterprise.inner", "enterprise.outer"}
    assert all("failed re-check on load" in f["note"] for f in s["suspended_formulas"])
    assert [k["name"] for k in s["flagged_kernels"]] == ["job"]
    with pytest.raises(FormulaError, match="is suspended"):
        h.registry.call("enterprise.inner", {"x": {"value": 1, "unit": "n"}}, "sara")


def propose_own_kernel(h, name, calls, at_one):
    own = kernel(name, "inner", at_one)
    own["examples"][0]["formula"] = calls
    return h.kernels.propose(knowledge.kernel_from_draft(own, "user", "sara", "sara"))


def approve_own_kernel(h, *args):
    return h.approve_kernel(h.settings.users["sara"], propose_own_kernel(h, *args).name)


def test_formulas_corrected_together_stop_only_what_no_longer_works_with_all_of_them(deployment):
    c, h, _ = client(deployment)
    load(c, [INNER, OUTER, JOB])
    approve_own_kernel(h, "own", "enterprise.outer", 3)
    approve_mine(h, formula("mine", "enterprise.outer(x=x)", 3, inputs=EACH))
    before = state(h)
    # in between, outer gives 201: nobody ever sees that
    together = [formula("inner", "x * 200", 200), formula("outer", "enterprise.inner(x=x) / 100 + 1", 3)]
    r = load(c, [*together, JOB]).json()
    assert r["published"] and r["kernels_flagged"] == [] and r["user_formulas_stopped"] == []
    assert [i["change"] for i in r["items"]] == ["changed", "changed", "unchanged"]
    assert state(h)[1] == before[1] and h.registry.get("user.sara.mine").status == "active"
    worse = [formula("inner", "x * 3", 3), formula("outer", "enterprise.inner(x=x) + 1", 4), formula("free", "x", 1)]
    r = load(c, worse).json()
    assert r["user_formulas_stopped"] == ["user.sara.mine"]
    assert [(k["name"], k["note"]) for k in r["kernels_flagged"]] == [
        (
            name,
            "enterprise.inner v3 saved, enterprise.outer v3 saved: enterprise.outer {'x': 1}: expected 3, got 4.0",
        )
        for name in ("job", "own")
    ]


def test_a_load_compares_each_waiting_formula_with_each_company_one_once(deployment, monkeypatch):
    c, h, _ = client(deployment)
    approve_mine(h, *[formula(f"mine{n}", f"x * {n}.5", n + 0.5) for n in range(3)])
    compared, real = [], FormulaRegistry._compare
    monkeypatch.setattr(FormulaRegistry, "_compare", lambda r, f, e: compared.append((f.name, e.name)) or real(r, f, e))
    assert load(c, [formula(f"f{n}", f"x * {n}", n) for n in range(4)]).json()["published"]
    assert sorted(compared) == [(f"mine{n}", f"f{m}") for n in range(3) for m in range(4)]


def test_a_users_formula_stops_when_the_company_one_it_needs_changes(deployment):
    c, h, _ = client(deployment)
    load(c, INNER)
    approve_mine(h, formula("close", "enterprise.inner(x=x) + 9", 11))  # takes what inner takes: waits for review
    assert h.registry.get("user.sara.close").status == "pending_review"
    for name, expression in (("mine", "enterprise.inner(x=x) + 5"), ("other", "x + 0.5")):
        approve_mine(h, formula(name, expression, 7 if name == "mine" else 1.5, inputs=EACH))
    changed = formula("inner", "x * 3", 3)
    want = ["user.sara.mine"]
    assert load(c, changed, publish=False).json()["user_formulas_stopped"] == want
    assert h.registry.get("user.sara.mine").status == "active"
    assert load(c, changed).json()["user_formulas_stopped"] == want
    f = h.registry.get("user.sara.mine")
    assert f.status == "suspended" and "expected 7, got 8" in f.review_note
    assert h.registry.get("user.sara.other").status == "active"
    assert h.registry.get("user.sara.close").status == "pending_review"


@pytest.mark.parametrize("clash", [{"name": "mine"}, {"quantity": "mine"}])
def test_the_check_lists_every_user_formula_that_stops_down_the_chain(deployment, clash):
    c, h, _ = client(deployment)
    chain = [("mine", "x * 2", 2), ("calls", "user.sara.mine(x=x)", 2), ("calls_calls", "user.sara.calls(x=x) + 1", 3)]
    approve_mine(h, *[formula(*f, inputs=EACH) for f in chain], formula("free", "x", 1, inputs=EACH))
    company = formula("theirs", "x * 7", 7) | clash
    want = ["user.sara.mine", "user.sara.calls", "user.sara.calls_calls"]
    assert load(c, company, publish=False).json()["user_formulas_stopped"] == want
    assert h.registry.get("user.sara.calls").status == "active"
    assert load(c, company).json()["user_formulas_stopped"] == want
    assert {q: v[1] for q, v in state(h)[0].items() if q in want} == dict.fromkeys(want, "suspended")
    assert state(make_harness(deployment, [])[0]) == state(h)


def test_a_users_formula_close_to_a_newly_published_one_waits_for_review_once(deployment):
    c, h, _ = client(deployment)
    approve_mine(h, formula("mine", "x * 2.1", 2.1), formula("calls", "user.sara.mine(x=x)", 2.1, inputs=EACH))
    approve_own_kernel(h, "own", "user.sara.mine", 2.1)
    r = load(c, INNER).json()
    assert r["user_formulas_stopped"] == ["user.sara.mine", "user.sara.calls"]
    assert [(k["name"], k["owner"]) for k in r["kernels_flagged"]] == [("own", "sara")]
    [note] = json.loads(h.registry.get("user.sara.mine").review_note)["near_duplicates"]
    assert note["near_duplicate_of"] == "enterprise.inner" and note["comparison"][0] == {
        "inputs": {"x": 1},
        "enterprise": 2,
        "user": 2.1,
    }
    body = {"formula": "user.sara.mine", "approved": True}
    assert c.post("/api/formulas/review", headers=OMAR, json=body).json()["status"] == "active"
    assert load(c, formula("inner", "x * 3", 3)).json()["user_formulas_stopped"] == []
    c, h, _ = client(deployment)  # neither a new version nor a restart asks again
    assert h.registry.get("user.sara.mine").status == "active"
    assert load(c, formula("twin", "x * 4", 4)).json()["user_formulas_stopped"] == [
        "user.sara.mine"
    ]  # another one does
    approve_mine(h, formula("mine", "x * 2.2", 2.2))  # and so does a new version of theirs
    assert h.registry.get("user.sara.mine").status == "pending_review"
    assert _compared(h) == {"enterprise.inner": 2.2, "enterprise.twin": 2.2}
    assert load(c, formula("third", "x * 5", 5)).json()["user_formulas_stopped"] == []  # it waits already
    assert _compared(h) == {"enterprise.inner": 2.2, "enterprise.twin": 2.2, "enterprise.third": 2.2}


def _compared(h):
    note = json.loads(h.registry.get("user.sara.mine").review_note)
    return {n["near_duplicate_of"]: n["comparison"][0]["user"] for n in note["near_duplicates"]}


@pytest.mark.parametrize("count", [2, 3])
@pytest.mark.parametrize("saved_first", [True, False])
def test_one_approval_settles_every_company_formula_with_the_same_inputs(deployment, count, saved_first):
    c, h, _ = client(deployment)
    company = [formula(f"company{n}", f"x * {n}", n) for n in range(1, count + 1)]
    mine = formula("mine", "x * 9", 9)
    if saved_first:
        approve_mine(h, mine)
        load(c, company)
    else:
        load(c, company)
        approve_mine(h, mine)
    assert _compared(h) == {f"enterprise.company{n}": 9 for n in range(1, count + 1)}
    body = {"formula": "user.sara.mine", "approved": True}
    assert c.post("/api/formulas/review", headers=OMAR, json=body).json()["status"] == "active"
    apart = {"inputs": EACH, "tests": [{"inputs": {"x": 1}, "expected": 1}]}
    assert load(c, formula("apart", "x", 1) | apart, publish=False).json()["user_formulas_stopped"] == []
    for _ in range(2):
        c, h, _ = client(deployment)
        assert h.registry.get("user.sara.mine").status == "active"


def test_a_review_an_earlier_release_asked_for_covers_only_what_it_showed(deployment):
    c, h, _ = client(deployment)
    load(c, [INNER, formula("twin", "x * 4", 4)])
    approve_mine(h, formula("mine", "x * 9", 9))
    h.registry.get("user.sara.mine").review_note = json.dumps({"near_duplicate_of": "enterprise.inner"})
    h.save_state()
    c, h, _ = client(deployment)
    body = {"formula": "user.sara.mine", "approved": True}
    assert c.post("/api/formulas/review", headers=OMAR, json=body).json()["status"] == "pending_review"
    assert _compared(h) == {"enterprise.twin": 9}
    assert c.post("/api/formulas/review", headers=OMAR, json=body).json()["status"] == "active"
    assert client(deployment)[1].registry.get("user.sara.mine").status == "active"


@pytest.mark.parametrize(
    ("again", "status"), [(formula("mine", "x * 2", 2), "pending_review"), (None, "active")], ids=["held", "changed"]
)
def test_a_new_version_of_a_users_formula_stops_the_ones_it_breaks_at_once(deployment, again, status):
    c, h, _ = client(deployment)
    load(c, INNER)
    chain = [("mine", "x * 2", 2), ("calls", "user.sara.mine(x=x)", 2), ("calls_calls", "user.sara.calls(x=x) + 1", 3)]
    approve_mine(h, *[formula(*f, inputs=EACH) for f in chain], formula("free", "x", 1, inputs=EACH))
    approve_own_kernel(h, "own", "user.sara.calls_calls", 3)
    approve_mine(h, again or formula("mine", "x * 3", 3, inputs=EACH))
    stopped = ["user.sara.calls", "user.sara.calls_calls"]
    assert h.kernels.find(("user", "sara", "own")).status == "flagged"
    [entry] = [e["record"] for e in h.audit.tail(20) if e["kind"] == "kernels_flagged"]
    assert entry["kernels"][0]["note"].startswith("user.sara.mine v2 saved: user.sara.calls_calls")
    now = {q: v[1] for q, v in state(h)[0].items() if q.startswith("user.")}
    assert now == {"user.sara.mine": status, "user.sara.free": "active"} | dict.fromkeys(stopped, "suspended")
    unrelated = formula("z", "y", 1, inputs=[{"name": "y", "unit": "q"}], tests=[{"inputs": {"y": 1}, "expected": 1}])
    assert load(c, unrelated, publish=False).json()["user_formulas_stopped"] == []
    assert state(make_harness(deployment, [])[0]) == state(h)


def test_a_users_formula_is_not_held_for_a_withdrawn_company_one(deployment):
    c, h, _ = client(deployment)
    load(c, [INNER, formula("twin", "x * 4", 4)])
    c.post("/api/admin/formulas/inner/withdraw", headers=OMAR)
    approve_mine(h, formula("mine", "x * 9", 9))
    assert _compared(h) == {"enterprise.twin": 9}
    c.post("/api/admin/formulas/twin/withdraw", headers=OMAR)
    approve_mine(h, formula("other", "x * 8", 8))
    assert h.registry.get("user.sara.other").status == "active"


def test_a_users_formulas_that_call_in_a_circle_are_refused(deployment):
    _, h, _ = client(deployment)
    approve_mine(h, formula("a", "x", 1, inputs=EACH), formula("b", "user.sara.a(x=x)", 1, inputs=EACH))
    before = state(h)
    with pytest.raises(FormulaError, match="calls it back"):
        approve_mine(h, formula("a", "x if x < 2 else user.sara.b(x=x - 1)", 1, inputs=EACH))
    assert state(h) == before
    approve_mine(h, formula("a", "x if x < 2 else user.sara.a(x=x - 1)", 1, inputs=EACH))  # itself: that still loads
    assert state(make_harness(deployment, [])[0]) == state(h)


def test_a_withdrawn_company_formula_does_not_keep_another_one_in_use(deployment):
    c, _, _ = client(deployment)
    load(c, [INNER, OUTER])
    assert c.post("/api/admin/formulas/inner/withdraw", headers=OMAR).status_code == 400  # outer calls it
    assert c.post("/api/admin/formulas/outer/withdraw", headers=OMAR).status_code == 200
    assert c.post("/api/admin/formulas/inner/withdraw", headers=OMAR).status_code == 200


def test_a_formula_whose_own_tests_miss_the_change_stops_with_the_one_it_calls(deployment):
    c, h, _ = client(deployment)
    load(c, INNER)
    two_tests = [{"inputs": {"x": 1}, "expected": 2}, {"inputs": {"x": 5}, "expected": 10}]
    approve_mine(h, formula("first", "x * 2", 2, inputs=EACH))
    approve_mine(h, formula("second", "enterprise.inner(x=x)", 2, inputs=EACH, tests=two_tests))
    approve_mine(h, formula("first", "user.sara.second(x=x)", 2, inputs=EACH))  # tested at 1 only
    changed = formula("inner", "x * 2 if x < 3 else 0", 2)
    assert load(c, changed).json()["user_formulas_stopped"] == ["user.sara.first", "user.sara.second"]
    assert "user.sara.second is suspended" in h.registry.get("user.sara.first").review_note


def test_a_kernel_stops_with_the_formula_it_uses_even_when_its_own_example_still_holds(deployment):
    _, h, _ = client(deployment)
    two_tests = [{"inputs": {"x": 1}, "expected": 2}, {"inputs": {"x": 5}, "expected": 10}]
    approve_mine(h, formula("first", "x * 2", 2, inputs=EACH))
    approve_mine(h, formula("second", "user.sara.first(x=x)", 2, inputs=EACH, tests=two_tests))
    approve_own_kernel(h, "own", "user.sara.second", 2)
    approve_mine(h, formula("first", "x * 2 if x < 3 else 0", 2, inputs=EACH))  # the example is at 1
    note = h.kernels.find(("user", "sara", "own")).flag_note
    assert note == "user.sara.second v1 suspended: user.sara.second: user.sara.second is suspended"
    assert state(make_harness(deployment, [])[0]) == state(h)


def test_rejecting_a_formula_stops_the_ones_that_call_it(deployment):
    _, h, _ = client(deployment)
    approve_mine(h, formula("mine", "x * 2.1", 2.1), formula("calls", "user.sara.mine(x=x)", 2.1, inputs=EACH))
    f = h.registry.get("user.sara.mine")  # as a release that did not stop its callers at once could leave it
    f.status, f.review_note = "pending_review", json.dumps({"near_duplicate_of": "enterprise.net_margin"})
    h.review_formula(h.settings.users["omar"], "user.sara.mine", False)
    assert [h.registry.get(f"user.sara.{n}").status for n in ("mine", "calls")] == ["suspended", "suspended"]


def test_a_users_formula_stops_when_the_company_one_it_needs_is_withdrawn(deployment):
    c, h, _ = client(deployment)
    load(c, INNER)
    approve_mine(h, formula("mine", "enterprise.inner(x=x) + 5", 7, inputs=EACH))
    r = c.post("/api/admin/formulas/inner/withdraw", headers=OMAR)
    assert r.json()["user_formulas_stopped"] == ["user.sara.mine"]
    assert h.registry.get("user.sara.mine").status == "suspended"


def test_when_a_publish_cannot_be_saved_nothing_changes(deployment, monkeypatch):
    c, h, _ = client(deployment)
    load(c, [INNER])
    before = state(h)

    def full():
        raise OSError("no space left on device")

    monkeypatch.setattr(h, "save_state", full)
    assert load(c, [formula("inner", "x * 3", 3), kernel("job", "inner", 3)]).status_code == 500
    assert c.post("/api/admin/formulas/inner/withdraw", headers=OMAR).status_code == 500
    assert c.post("/api/admin/kernels/enterprise/regional_margin/withdraw", headers=OMAR).status_code == 500
    assert state(h) == before


@pytest.mark.parametrize("act", ["review", "reject", "approve draft", "stage draft", "approve kernel", "retire kernel"])
def test_what_a_user_or_admin_decides_is_undone_when_it_cannot_be_saved(deployment, monkeypatch, act):
    c, h, _ = client(deployment)
    sara, omar = h.settings.users["sara"], h.settings.users["omar"]
    load(c, INNER)
    approve_own_kernel(h, "used", "enterprise.inner", 2)
    approve_mine(h, formula("mine", "x * 9", 9))
    propose_own_kernel(h, "own", "enterprise.inner", 2)
    draft = knowledge.FormulaSpec.model_validate(formula("late", "x * 8", 8)).build("user.sara", "sara")
    did = h.stage_formula("sara", draft)
    h.save_state()
    acts = {
        "review": lambda: h.review_formula(omar, "user.sara.mine", True),
        "reject": lambda: h.review_formula(omar, "user.sara.mine", False),
        "approve draft": lambda: h.approve_formula_draft(sara, did),
        "stage draft": lambda: h.stage_formula("sara", draft),
        "approve kernel": lambda: h.approve_kernel(sara, "own"),
        "retire kernel": lambda: h.retire_kernel(sara, "used"),
    }

    def everything(x):
        return x.registry.dump(), x.kernels.dump(), {d: f.to_dict() for d, (_, f) in x.drafts.items()}

    before = everything(h)

    def fails(a, b):
        raise OSError("no space left on device")

    with monkeypatch.context() as m:
        m.setattr(os, "replace", fails)
        with pytest.raises(OSError, match="no space left"):
            acts[act]()
    assert everything(h) == before == everything(make_harness(deployment, [])[0])
    acts[act]()  # and once there is room it goes through
    assert everything(h) != before and everything(h) == everything(make_harness(deployment, [])[0])


@pytest.mark.parametrize("failing", ["formulas.json", "kernels.json", "permissions.json", "drafts.json"])
def test_a_publish_that_fails_half_way_through_saving_leaves_no_trace(deployment, monkeypatch, failing):
    c, h, _ = client(deployment)
    load(c, [INNER, kernel("job", "inner", 2)])
    before, real = state(h), os.replace

    def fails(a, b):
        if str(b).endswith(failing) and not failed:
            failed.append(b)
            raise OSError("input/output error")
        real(a, b)

    failed = []
    monkeypatch.setattr(os, "replace", fails)
    assert load(c, [formula("inner", "x * 3", 3), kernel("job", "inner", 3)]).status_code == 500
    assert failed and state(h) == before and state(make_harness(deployment, [])[0]) == before
    assert not list(h.state_dir.glob("*.tmp")) and not list(h.state_dir.glob(".*.tmp"))
    assert load(c, formula("inner", "x * 3", 3)).json()["published"] is True


@pytest.mark.parametrize("act", ["publish", "withdraw"])
def test_nothing_else_changes_between_the_trial_and_the_change(deployment, monkeypatch, act):
    c, h, _ = client(deployment)
    name = "plan" if act == "publish" else "effects"
    sara, real, others = h.settings.users["sara"], getattr(knowledge, name), []
    draft = h.stage_formula("sara", knowledge.FormulaSpec(**DRAFT).build("user.sara", "sara"))

    mine = knowledge.kernel_from_draft(kernel("own", "net_margin", 0.25), "user", "sara", "sara")
    mine.examples[0].inputs = {"revenue": 100, "cost": 75}

    def plan_while_a_user_saves(*args):
        out = real(*args)
        others.append(threading.Thread(target=lambda: h.approve_formula_draft(sara, draft)))
        others.append(threading.Thread(target=lambda: h.kernels.propose(mine)))
        for t in others:
            t.start()
        for t in others:
            t.join(0.3)
        return out

    if act == "withdraw":
        load(c, INNER)
    monkeypatch.setattr(knowledge, name, plan_while_a_user_saves)
    if act == "publish":
        assert load(c, INNER).json()["published"] is True
    else:
        assert c.post("/api/admin/formulas/inner/withdraw", headers=OMAR).status_code == 200
    for t in others:
        t.join(5)
    assert h.kernels.find(("user", "sara", "own")) is not None
    want = "active" if act == "publish" else "suspended"
    assert "user.sara.cost_ratio" in state(h)[0] and h.registry.get("enterprise.inner").status == want


def test_withdrawing_takes_a_formula_or_kernel_out_and_publishing_brings_it_back(deployment):
    c, h, _ = client(deployment)
    load(c, [INNER, OUTER, JOB])
    r = c.post("/api/admin/formulas/inner/withdraw", headers=OMAR)
    assert r.status_code == 400 and "used by enterprise.outer" in r.json()["detail"]
    r = c.post("/api/admin/formulas/outer/withdraw", headers=OMAR)
    assert r.status_code == 200 and [k["name"] for k in r.json()["kernels_flagged"]] == ["job"]
    r = c.post("/api/admin/kernels/enterprise/regional_margin/withdraw", headers=OMAR)
    assert r.status_code == 200 and r.json()["kernels_flagged"] == []
    for x in (h, make_harness(deployment, [])[0]):
        assert x.registry.get("enterprise.outer").status == "suspended" and x.kernels.visible("sara") == []
        with pytest.raises(FormulaError, match="is suspended"):
            x.registry.call("enterprise.outer", {"x": {"value": 1, "unit": "n"}}, "sara")
        with pytest.raises(KernelError):
            x.kernels.load("regional_margin", "sara")
    assert {"formula_withdrawn", "kernel_withdrawn"} <= {e["kind"] for e in h.audit.tail(10)}
    for path in ("formulas/outer", "formulas/none", "kernels/enterprise/regional_margin", "kernels/user/job"):
        assert c.post(f"/api/admin/{path}/withdraw", headers=OMAR).status_code == 400
    # its name and quantity are free again for a user, until the company publishes it once more
    approve_mine(h, formula("outer", "x + 7", 8, inputs=EACH))
    assert h.registry.get("user.sara.outer").status == "active"
    r = load(c, [OUTER, JOB])
    assert by_name(r) == {"outer": ("changed", 2), "job": ("changed", 2)}
    assert r.json()["user_formulas_stopped"] == ["user.sara.outer"] and h.kernels.load("job", "sara").version == 2


def test_the_export_loads_into_another_company_unchanged(deployment, tmp_path):
    c, _h, _ = client(deployment)
    ranged = formula(
        "ranged", "x / 4", 0.25, inputs=[{"name": "x", "unit": "n", "min": 0, "max": 9}], source="Policy 2"
    )
    load(c, [INNER, OUTER, JOB | {"layer": "domain", "source": "Manual 4"}, ranged, formula("gone", "x - 1", 0)])
    c.post("/api/admin/formulas/gone/withdraw", headers=OMAR)
    c.post("/api/admin/kernels/enterprise/regional_margin/withdraw", headers=OMAR)
    r = c.get("/api/admin/knowledge/export", headers=OMAR)
    assert "attachment" in r.headers["content-disposition"]
    assert [k["name"] for k in r.json()["kernels"]] == ["job"]
    assert by_name(load(c, r.json(), publish=False)) == dict.fromkeys(
        ["net_margin", "inner", "outer", "ranged", "job"], ("unchanged", 1)
    )
    empty = tmp_path / "other" / "data"
    (empty / "files").mkdir(parents=True)
    (empty / "permissions.json").write_text("{}")
    c2, h2, _ = client(empty)
    assert state(h2) == ({}, {}) and load(c2, r.json()).json()["published"] is True
    assert h2.registry.get("enterprise.ranged").inputs[0].max == 9
    assert (h2.kernels.load("job", "sara").layer, h2.kernels.load("job", "sara").source) == ("domain", "Manual 4")


def test_the_shipped_example_is_in_the_format_the_page_takes(deployment):
    from pathlib import Path

    c, _h, _ = client(deployment)
    data = read_config(Path("example/harness.json")).data_dir
    root = Path("example") / data
    files = [root / "formulas.json", *sorted((root / "kernels" / "enterprise").glob("*.json"))]
    r = load(c, *[p.read_bytes() for p in files])
    assert r.json()["published"] is True and len(r.json()["items"]) > len(files)
    block = re.search(r"### Loading formulas and kernels.*?```json\n(.*?)```", Path("README.md").read_text(), re.S)
    assert block is not None
    assert by_name(load(c, block[1].encode(), publish=False))["margin_by_region"] == ("new", 1)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/admin/knowledge"),
        ("GET", "/api/admin/knowledge/export"),
        ("POST", "/api/admin/knowledge"),
        ("POST", "/api/admin/formulas/net_margin/withdraw"),
        ("POST", "/api/admin/kernels/enterprise/regional_margin/withdraw"),
    ],
)
def test_only_an_admin_may(deployment, method, path):
    c, h, _ = client(deployment)
    before, files = state(h), {"files": ("a.json", json.dumps(INNER))} if path.endswith("knowledge") else None
    for headers, code in ((SARA, 403), ({}, 401)):
        got = c.request(method, path, headers=headers, files=files, data={"publish": "true"} if files else None)
        assert got.status_code == code
    sara = h.settings.users["sara"]
    for call in (
        lambda: h.load_knowledge(sara, [("a.json", json.dumps(INNER).encode())], True),
        lambda: h.withdraw_formula(sara, "net_margin"),
        lambda: h.withdraw_kernel(sara, "enterprise", "regional_margin"),
    ):
        with pytest.raises(PermissionError):
            call()
    assert state(h) == before


def test_a_load_has_a_size_limit(deployment, monkeypatch):
    c, h, _ = client(deployment)
    h.limits.max_upload_bytes = len(json.dumps(INNER)) + 10
    assert load(c, INNER).status_code == 200
    assert load(c, OUTER, INNER).status_code == 413  # together
    monkeypatch.setattr(knowledge, "MAX_ITEMS", 2)
    got = knowledge.read([("a", json.dumps([INNER, OUTER]).encode()), ("b", json.dumps(JOB).encode())], "omar")
    assert len(got.formulas) == 2 and got.kernels == [] and "more than 2" in got.items[0].error


def test_the_admin_page_runs_under_its_own_policy(deployment):
    c, _, _ = client(deployment)
    page, chat = c.get("/admin"), c.get("/")
    assert page.status_code == 200 and "Load formulas and kernels" in page.text and 'href="/admin"' in chat.text
    policies = [r.headers["content-security-policy"] for r in (page, chat)]
    assert policies[0] != policies[1] and all("'unsafe-inline'" not in p for p in policies)
    assert " style=" not in page.text and not re.search(r"\son[a-z]+=", page.text)
    import base64
    import hashlib

    for tag in ("script", "style"):
        body = re.search(rf"<{tag}>(.*?)</{tag}>", page.text, re.S)[1]
        assert base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() in policies[0]


def test_by_dependency_keeps_the_order_where_it_can():
    r = FormulaRegistry()
    made = [knowledge.FormulaSpec(**f).build("enterprise", "a") for f in (OUTER, formula("solo", "x", 1), INNER)]
    assert [f.name for f in by_dependency(made)] == ["solo", "inner", "outer"]
    self_calling = knowledge.FormulaSpec(**formula("me", "enterprise.me(x=x - 1) if x > 1 else 1", 1)).build(
        "enterprise", "a"
    )
    needs_it = knowledge.FormulaSpec(**formula("user_of_me", "enterprise.me(x=x)", 1)).build("enterprise", "a")
    assert by_dependency([needs_it, self_calling]) == [self_calling, needs_it]
    store = KernelStore(r)
    with pytest.raises(KernelError, match="approved by its owner"):
        store.publish(knowledge.kernel_from_draft(JOB, "user", "sara", "sara"), "omar")
