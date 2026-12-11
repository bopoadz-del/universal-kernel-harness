import pytest

from kharness.formulas import Formula, FormulaError, FormulaInput, FormulaRegistry, FormulaTest


def ent(name="net_margin", quantity="net_margin", expr="(revenue - cost) / revenue"):
    return Formula(
        name,
        "enterprise",
        quantity,
        "ratio",
        [FormulaInput("revenue", "SAR", 0), FormulaInput("cost", "SAR", 0)],
        expr,
        [FormulaTest({"revenue": 100, "cost": 75}, 0.25)],
        "fin",
    )


def test_save_and_call_with_units_and_ranges():
    r = FormulaRegistry()
    r.save(ent())
    rec = r.call(
        "enterprise.net_margin", {"revenue": {"value": 200, "unit": "SAR"}, "cost": {"value": 150, "unit": "SAR"}}, "u1"
    )
    assert rec.output == 0.25 and rec.id in r.calls
    with pytest.raises(FormulaError, match="unit"):
        r.call(
            "enterprise.net_margin",
            {"revenue": {"value": 200, "unit": "USD"}, "cost": {"value": 1, "unit": "SAR"}},
            "u1",
        )
    with pytest.raises(FormulaError, match="minimum"):
        r.call(
            "enterprise.net_margin",
            {"revenue": {"value": -5, "unit": "SAR"}, "cost": {"value": 1, "unit": "SAR"}},
            "u1",
        )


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


@pytest.mark.parametrize(
    "expr", ["__import__('os').system('ls')", "open('x')", "(1).__class__", "[1,2]", "'a' * 3", "lambda: 1"]
)
def test_unsafe_expressions_refused(expr):
    r = FormulaRegistry()
    with pytest.raises(FormulaError):
        r.save(ent(expr=expr))


def test_user_formula_calls_enterprise_and_collision_tiers():
    r = FormulaRegistry()
    r.save(ent())
    pct = Formula(
        "margin_pct",
        "user.u1",
        "margin_percent",
        "%",
        [FormulaInput("revenue", "SAR"), FormulaInput("cost", "SAR")],
        "enterprise.net_margin(revenue=revenue, cost=cost) * 100",
        [FormulaTest({"revenue": 100, "cost": 75}, 25.0)],
        "u1",
    )
    saved = r.save(pct)
    assert saved.status == "pending_review"  # same inputs as an enterprise formula: tier 3 flag
    assert "near_duplicate_of" in saved.review_note
    r.clear_review("user.u1.margin_pct", True, "admin")
    assert r.get("user.u1.margin_pct").status == "active"

    with pytest.raises(FormulaError, match="tier 1"):
        r.save(
            Formula(
                "net_margin", "user.u1", "x", "ratio", [FormulaInput("a", "SAR")], "a", [FormulaTest({"a": 1}, 1)], "u1"
            )
        )
    with pytest.raises(FormulaError, match="tier 2"):
        r.save(
            Formula(
                "my_margin",
                "user.u1",
                "net_margin",
                "ratio",
                [FormulaInput("a", "SAR")],
                "a",
                [FormulaTest({"a": 1}, 1)],
                "u1",
            )
        )


def test_enterprise_publish_suspends_colliding_user_formula():
    r = FormulaRegistry()
    r.save(
        Formula(
            "gross",
            "user.u1",
            "gross_profit",
            "SAR",
            [FormulaInput("a", "SAR"), FormulaInput("b", "SAR")],
            "a - b",
            [FormulaTest({"a": 3, "b": 1}, 2)],
            "u1",
        )
    )
    r.save(
        Formula(
            "gross_profit",
            "enterprise",
            "gross_profit",
            "SAR",
            [FormulaInput("rev", "SAR"), FormulaInput("cogs", "SAR")],
            "rev - cogs",
            [FormulaTest({"rev": 3, "cogs": 1}, 2)],
            "fin",
        )
    )
    assert r.get("user.u1.gross").status == "suspended"


def test_user_cannot_see_other_users_formula():
    r = FormulaRegistry()
    r.save(Formula("x", "user.u2", "q", "n", [FormulaInput("a", "n")], "a * 2", [FormulaTest({"a": 1}, 2)], "u2"))
    with pytest.raises(FormulaError, match="not visible"):
        r.call("user.u2.x", {"a": {"value": 1, "unit": "n"}}, "u1")


def test_exponent_cap():
    r = FormulaRegistry()
    f = Formula(
        "grow", "enterprise", "grow", "n", [FormulaInput("a", "n")], "a ** 100", [FormulaTest({"a": 1.0001}, 1)], "x"
    )
    with pytest.raises(FormulaError, match="exponent too large"):
        r.save(f)  # 1.0001 ** 100 is small: only the exponent cap stops it


@pytest.mark.parametrize(
    ("expr", "inputs", "needle"),
    [
        ("a * 1000000000000 * 1000000000000", {"a": 2}, "magnitude"),
        ("a * a * a * a * a * a", {"a": 1e6}, "magnitude"),
        ("100000000000000000000000000000 + a", {"a": 1}, "magnitude"),
        ("exp(a)", {"a": 1000}, r"exp\(\) failed"),
        ("sqrt(a)", {"a": -1}, r"sqrt\(\) failed"),
        ("min()", {"a": 1}, r"min\(\) failed"),
        ("a / (a - a)", {"a": 1}, "division by zero"),
        ("a + True", {"a": 1}, "numeric constants"),
    ],
)
def test_arithmetic_is_bounded(expr, inputs, needle):
    r = FormulaRegistry()
    f = Formula("q", "enterprise", "q", "n", [FormulaInput("a", "n")], expr, [FormulaTest(inputs, 0)], "x")
    with pytest.raises(FormulaError, match=needle):
        r.save(f)


def test_huge_input_is_refused_at_call_time():
    r = FormulaRegistry()
    r.save(ent())
    with pytest.raises(FormulaError, match="magnitude"):
        r.call(
            "enterprise.net_margin",
            {"revenue": {"value": 10**30, "unit": "SAR"}, "cost": {"value": 1, "unit": "SAR"}},
            "u",
        )
    with pytest.raises(FormulaError, match="inputs must be an object"):
        r.call("enterprise.net_margin", [1, 2], "u")


def test_formula_draft_validation():
    from kharness.formulas import formula_from_draft

    good = {
        "name": "r",
        "quantity": "r",
        "unit": "ratio",
        "inputs": [{"name": "a", "unit": "n"}],
        "expression": "a / 2",
        "tests": [{"inputs": {"a": 2}, "expected": 1}],
    }
    assert formula_from_draft(good, "user.u", "u").qualified == "user.u.r"
    for broken in (
        dict(good, inputs=[{"name": "a"}]),
        dict(good, tests=[{"inputs": {"a": "2"}, "expected": 1}]),
        dict(good, name="bad name!"),
        dict(good, extra=1),
        dict(good, expression="__import__('os')"),
        dict(good, inputs=[{"name": "a", "unit": "n"}, {"name": "a", "unit": "n"}]),
        "not an object",
    ):
        with pytest.raises(FormulaError):
            formula_from_draft(broken, "user.u", "u")


def test_saved_user_formula_failing_recheck_is_suspended_not_fatal():
    r = FormulaRegistry()
    r.save(ent())
    user = Formula(
        "pct",
        "user.u1",
        "pct",
        "%",
        [FormulaInput("revenue", "SAR")],
        "enterprise.net_margin(revenue=revenue, cost=0) * 100",
        [FormulaTest({"revenue": 100}, 100)],
        "u1",
    )
    r.save(user)
    dumped = r.dump()
    dumped[0]["expression"] = "(revenue - cost) / revenue * 2"  # the enterprise formula changed meanwhile
    dumped[0]["tests"][0]["expected"] = 0.5
    r2 = FormulaRegistry()
    r2.load(dumped)
    assert r2.get("user.u1.pct").status == "suspended" and "re-check" in r2.get("user.u1.pct").review_note


def test_expression_length_limit_is_exactly_2000_characters():
    from kharness.formulas import MAX_EXPRESSION_CHARS, FormulaSpec, validate_expression

    assert MAX_EXPRESSION_CHARS == 2000
    at_limit = "max(" + ",".join(["1"] * 998) + ")"  # 2000 characters, shallow, parses
    assert len(at_limit) == 2000
    validate_expression(at_limit)
    over = at_limit + " "
    assert len(over) == 2001
    with pytest.raises(FormulaError, match="longer than 2000 characters"):
        validate_expression(over)
    spec = {
        "name": "long",
        "quantity": "long",
        "unit": "count",
        "inputs": [],
        "tests": [{"inputs": {}, "expected": 1}],
    }
    assert FormulaSpec.model_validate({**spec, "expression": at_limit}).expression == at_limit
    with pytest.raises(ValueError, match="2000"):
        FormulaSpec.model_validate({**spec, "expression": over})
