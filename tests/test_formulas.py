import pytest

from kharness.formulas import Formula, FormulaError, FormulaInput, FormulaRegistry, FormulaTest


def ent(name="net_margin", quantity="net_margin", expr="(revenue - cost) / revenue"):
    return Formula(name, "enterprise", quantity, "ratio", [FormulaInput("revenue", "SAR", 0), FormulaInput("cost", "SAR", 0)],
                   expr, [FormulaTest({"revenue": 100, "cost": 75}, 0.25)], "fin")


def test_save_and_call_with_units_and_ranges():
    r = FormulaRegistry()
    r.save(ent())
    rec = r.call("enterprise.net_margin", {"revenue": {"value": 200, "unit": "SAR"}, "cost": {"value": 150, "unit": "SAR"}}, "u1")
    assert rec.output == 0.25 and rec.id in r.calls
    with pytest.raises(FormulaError, match="unit"):
        r.call("enterprise.net_margin", {"revenue": {"value": 200, "unit": "USD"}, "cost": {"value": 1, "unit": "SAR"}}, "u1")
    with pytest.raises(FormulaError, match="minimum"):
        r.call("enterprise.net_margin", {"revenue": {"value": -5, "unit": "SAR"}, "cost": {"value": 1, "unit": "SAR"}}, "u1")


def test_formula_needs_passing_test():
    r = FormulaRegistry()
    f = ent()
    f.tests = []
    with pytest.raises(FormulaError, match="no test"):
        r.save(f)
    f = ent()
    f.tests = [FormulaTest({"revenue": 100, "cost": 75}, 0.5)]
    with pytest.raises(FormulaError, match="expected"):
        r.save(f)
    assert r.all() == []


@pytest.mark.parametrize("expr", ["__import__('os').system('ls')", "open('x')", "(1).__class__", "[1,2]", "'a' * 3", "lambda: 1"])
def test_unsafe_expressions_refused(expr):
    r = FormulaRegistry()
    with pytest.raises(FormulaError):
        r.save(ent(expr=expr))


def test_user_formula_calls_enterprise_and_collision_tiers():
    r = FormulaRegistry()
    r.save(ent())
    pct = Formula("margin_pct", "user.u1", "margin_percent", "%", [FormulaInput("revenue", "SAR"), FormulaInput("cost", "SAR")],
                  "enterprise.net_margin(revenue=revenue, cost=cost) * 100",
                  [FormulaTest({"revenue": 100, "cost": 75}, 25.0)], "u1")
    saved = r.save(pct)
    assert saved.status == "pending_review"  # same inputs as an enterprise formula: tier 3 flag
    assert "near_duplicate_of" in saved.review_note
    r.clear_review("user.u1.margin_pct", True, "admin")
    assert r.get("user.u1.margin_pct").status == "active"

    with pytest.raises(FormulaError, match="tier 1"):
        r.save(Formula("net_margin", "user.u1", "x", "ratio", [FormulaInput("a", "SAR")], "a", [FormulaTest({"a": 1}, 1)], "u1"))
    with pytest.raises(FormulaError, match="tier 2"):
        r.save(Formula("my_margin", "user.u1", "net_margin", "ratio", [FormulaInput("a", "SAR")], "a", [FormulaTest({"a": 1}, 1)], "u1"))


def test_enterprise_publish_suspends_colliding_user_formula():
    r = FormulaRegistry()
    r.save(Formula("gross", "user.u1", "gross_profit", "SAR", [FormulaInput("a", "SAR"), FormulaInput("b", "SAR")], "a - b",
                   [FormulaTest({"a": 3, "b": 1}, 2)], "u1"))
    r.save(Formula("gross_profit", "enterprise", "gross_profit", "SAR", [FormulaInput("rev", "SAR"), FormulaInput("cogs", "SAR")],
                   "rev - cogs", [FormulaTest({"rev": 3, "cogs": 1}, 2)], "fin"))
    assert r.get("user.u1.gross").status == "suspended"


def test_user_cannot_see_other_users_formula():
    r = FormulaRegistry()
    r.save(Formula("x", "user.u2", "q", "n", [FormulaInput("a", "n")], "a * 2", [FormulaTest({"a": 1}, 2)], "u2"))
    with pytest.raises(FormulaError, match="not visible"):
        r.call("user.u2.x", {"a": {"value": 1, "unit": "n"}}, "u1")
