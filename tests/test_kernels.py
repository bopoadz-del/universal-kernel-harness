import pytest

from kharness.formulas import Formula, FormulaInput, FormulaRegistry, FormulaTest
from kharness.kernels import Kernel, KernelError, KernelExample, KernelStore


@pytest.fixture
def store():
    r = FormulaRegistry()
    r.save(
        Formula(
            "double", "enterprise", "double", "n", [FormulaInput("a", "n")], "a * 2", [FormulaTest({"a": 2}, 4)], "x"
        )
    )
    return KernelStore(r)


def k(name="job", owner="u1", expected=6, layer="user"):
    return Kernel(
        name,
        "doubles things",
        "when doubling",
        ["call enterprise.double"],
        [KernelExample("enterprise.double", {"a": 3}, expected)],
        layer,
        owner or "x",
        owner if layer == "user" else None,
    )


def test_example_must_reproduce(store):
    with pytest.raises(KernelError, match="reproduce"):
        store.propose(k(expected=7))


def test_approval_and_visibility(store):
    store.propose(k())
    assert store.visible("u1") == []  # drafts are not visible
    with pytest.raises(KernelError, match="owner"):
        store.approve("user", "job", "u1", "u2")
    store.approve("user", "job", "u1", "u1")
    assert [x.name for x in store.visible("u1")] == ["job"]
    assert store.visible("u2") == []


def test_one_changed_character_unapproves(store):
    kern = store.propose(k())
    store.approve("user", "job", "u1", "u1")
    kern.purpose += "!"
    assert not kern.approved
    assert store.visible("u1") == []


def test_higher_layer_wins(store):
    store.propose(k(layer="enterprise", owner=None))
    store.approve("enterprise", "job", None, "admin")
    store.propose(k())
    store.approve("user", "job", "u1", "u1")
    assert store.load("job", "u1").layer == "enterprise"


def test_reverify_flags_broken_examples(store):
    store.propose(k())
    store.approve("user", "job", "u1", "u1")
    store.registry.get("enterprise.double").expression = "a * 3"
    flagged = store.reverify_all()
    assert [x.name for x in flagged] == ["job"] and flagged[0].status == "flagged"


def test_merge_candidates(store):
    for n in ("a", "b"):
        store.propose(k(name=n))
        store.approve("user", n, "u1", "u1")
    assert store.merge_candidates("u1")[0][:2] == ("a", "b")


def test_publishing_a_changed_formula_reverifies_and_unapproves_kernels(store):
    store.propose(k())
    store.approve("user", "job", "u1", "u1")
    other = store.propose(k(name="other"))
    store.approve("user", "other", "u1", "u1")
    other.examples = [KernelExample("enterprise.triple", {"a": 1}, 3)]
    other.approval_hash = other.content_hash()
    store.registry.save(
        Formula(
            "triple", "enterprise", "triple", "n", [FormulaInput("a", "n")], "a * 3", [FormulaTest({"a": 1}, 3)], "x"
        )
    )
    seen = []
    store.on_flagged.append(lambda ks, cause: seen.append(([x.name for x in ks], cause)))
    # a new version of enterprise.double that changes its result: only kernels using it are re-verified
    store.registry.save(
        Formula(
            "double", "enterprise", "double", "n", [FormulaInput("a", "n")], "a * 2.5", [FormulaTest({"a": 2}, 5)], "x"
        )
    )
    assert store.visible("u1") == [other] and seen == [(["job"], "enterprise.double v2 saved")]
    assert "expected 6" in store._kernels[("user", "u1", "job")].flag_note
    store.registry.save(
        Formula(
            "double", "enterprise", "double", "n", [FormulaInput("a", "n")], "a * 2", [FormulaTest({"a": 2}, 4)], "x"
        )
    )
    assert store.approve("user", "job", "u1", "u1").flag_note == ""  # right again: the old note goes


def test_kernel_using_a_formula_through_another_formula_is_reverified(store):
    store.registry.save(
        Formula(
            "quad",
            "enterprise",
            "quad",
            "n",
            [FormulaInput("a", "n")],
            "enterprise.double(a=a) * 2",
            [FormulaTest({"a": 1}, 4)],
            "x",
        )
    )
    kern = Kernel("q", "quad", "w", ["s"], [KernelExample("enterprise.quad", {"a": 1}, 4)], "user", "u1", "u1")
    store.propose(kern)
    store.approve("user", "q", "u1", "u1")
    store.registry.save(
        Formula(
            "double", "enterprise", "double", "n", [FormulaInput("a", "n")], "a * 3", [FormulaTest({"a": 2}, 6)], "x"
        )
    )
    assert kern.status == "flagged"


def test_suspending_a_formula_flags_its_kernels(store):
    store.registry.save(
        Formula("half", "user.u1", "half", "n", [FormulaInput("b", "n")], "b / 2", [FormulaTest({"b": 2}, 1)], "u1")
    )
    kern = Kernel("h", "halves", "w", ["s"], [KernelExample("user.u1.half", {"b": 4}, 2)], "user", "u1", "u1")
    store.propose(kern)
    store.approve("user", "h", "u1", "u1")
    store.registry.save(
        Formula("half", "enterprise", "half", "n", [FormulaInput("c", "n")], "c / 2", [FormulaTest({"c": 2}, 1)], "x")
    )
    assert store.registry.get("user.u1.half").status == "suspended" and kern.status == "flagged"


def test_boot_reverifies_saved_kernels_against_changed_seed_formulas(deployment):
    import json as _json

    from .conftest import make_harness

    h, _, _ = make_harness(deployment, [])
    assert "regional_margin" in [x["name"] for x in h.kernels.index("sara")]
    state = h.state_dir / "formulas.json"
    doc = _json.loads(state.read_text())
    doc["items"][0]["expression"] = "(revenue - cost) / cost"
    doc["items"][0]["tests"] = [{"inputs": {"revenue": 100, "cost": 75}, "expected": 25 / 75}]
    state.write_text(_json.dumps(doc))
    h2, _, _ = make_harness(deployment, [])
    assert "regional_margin" not in [x["name"] for x in h2.kernels.index("sara")]
    assert h2.audit.tail(1)[0]["kind"] == "kernels_flagged"


def test_malformed_kernel_draft():
    from kharness.kernels import kernel_from_draft

    with pytest.raises(KernelError, match="malformed"):
        kernel_from_draft(
            {"name": "x", "purpose": "p", "when_to_use": "w", "steps": [], "examples": []}, "user", "u", "u"
        )
