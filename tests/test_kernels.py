import pytest

from kharness.formulas import Formula, FormulaInput, FormulaRegistry, FormulaTest
from kharness.kernels import Kernel, KernelError, KernelExample, KernelStore


@pytest.fixture
def store():
    r = FormulaRegistry()
    r.save(Formula("double", "enterprise", "double", "n", [FormulaInput("a", "n")], "a * 2", [FormulaTest({"a": 2}, 4)], "x"))
    return KernelStore(r)


def k(name="job", owner="u1", expected=6, layer="user"):
    return Kernel(name, "doubles things", "when doubling", ["call enterprise.double"],
                  [KernelExample("enterprise.double", {"a": 3}, expected)], layer, owner or "x", owner if layer == "user" else None)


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
