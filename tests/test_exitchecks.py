"""Exit checks close every way a figure could slip through unverified."""

import pytest

from kharness.catalogue import Catalogue, PermissionsManifest
from kharness.exitchecks import check_answer, figure_matches, find_figures
from kharness.formulas import FormulaRegistry
from kharness.sandbox import Sandbox

from .conftest import FORMULAS


@pytest.fixture
def ctx(deployment):
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    fid = c.file_id_for("finance/sales.csv")
    row = sb.read_rows(fid, where={"region": "North"})["rows"][0]
    reg = FormulaRegistry()
    reg.load(FORMULAS)
    return c, sb, reg, row


def check(ctx, answer, question="", call_ids=frozenset(), user=("sara", {"finance"})):
    c, sb, reg, _ = ctx
    return check_answer(answer, question, sb.evidence, reg, set(call_ids), c, user[0], user[1])


@pytest.mark.parametrize(
    "figure",
    [
        "twelve thousand",
        "a million",
        "one million two hundred thousand",
        "forty-two percent",
        "1.2M",
        "3.4k",
        "2bn",
        "1.5 million",
        "-5",
        "−7",
        "(1,300)",
        "SAR1,250,000",
        "US$5",
        "$3",
        "5e6",
        "x5",
        "AB12",
        ".5",
    ],
)
def test_every_kind_of_untagged_figure_is_removed(ctx, figure):
    out = check(ctx, f"The value was {figure} last month.")
    assert len(out.removed) == 1 and out.removed[0]["reason"] == "no source", out
    assert "[figure removed]" in out.text and not out.passed


def test_scaled_and_currency_figures_verify_against_their_cell(ctx):
    _, _, _, row = ctx
    ptr = row["revenue"]["pointer"]
    for figure in ("1.2M", "1.2 million", "SAR1,200,000", "1,200k", "one million two hundred thousand", "1.2e6"):
        out = check(ctx, f"Revenue was {figure} [[src:{ptr}]].")
        assert out.removed == [] and "[1]" in out.text, (figure, out)
    out = check(ctx, f"Revenue was 1.3M [[src:{ptr}]].")
    assert out.removed and "does not match" in out.removed[0]["reason"]


def test_negative_figure_does_not_match_positive_source(ctx):
    _, _, _, row = ctx
    out = check(ctx, f"Revenue fell by -1,200,000 [[src:{row['revenue']['pointer']}]].")
    assert out.removed and "does not match" in out.removed[0]["reason"]


def test_text_source_is_compared_figure_by_figure_not_by_substring(deployment):
    (deployment / "files" / "finance" / "memo.md").write_text("Retention is 15% on every contract.")
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    ptr = sb.read_span(c.file_id_for("finance/memo.md"))["paragraphs"][0]["pointer"]
    reg = FormulaRegistry()
    ok = check_answer(f"Retention is 15% [[src:{ptr}]].", "", sb.evidence, reg, set(), c, "sara", {"finance"})
    assert ok.removed == []
    bad = check_answer(f"Retention is 5% [[src:{ptr}]].", "", sb.evidence, reg, set(), c, "sara", {"finance"})
    assert bad.removed and "does not match" in bad.removed[0]["reason"]
    assert not figure_matches(find_figures("5")[0], "1500")


def test_figure_in_table_far_from_its_tag_is_removed(ctx):
    _, _, _, row = ctx
    ptr = row["revenue"]["pointer"]
    table = f"| region | revenue | source |\n| North | 1,200,000 | see the sales file, column C [[src:{ptr}]] |"
    out = check(ctx, table)
    assert [r["figure"] for r in out.removed] == ["1,200,000"]
    near = check(ctx, f"| North | 1,200,000 | [[src:{ptr}]] |")
    assert near.removed == []


def test_second_figure_cannot_share_a_tag(ctx):
    _, _, _, row = ctx
    out = check(ctx, f"Revenue 999 and 1,200,000 [[src:{row['revenue']['pointer']}]].")
    assert [r["figure"] for r in out.removed] == ["999"]


def test_figures_inside_an_unverified_tag_never_reach_the_answer(ctx):
    out = check(ctx, "Total [[src:f_fake@1:Sheet1!B2 1,000,000]] as noted.")
    assert "1,000,000" not in out.text and "f_fake" not in out.text


def test_exit_check_rechecks_readability(ctx, deployment):
    """A value the user saw earlier is not a source once the user can no longer read its file."""
    c, sb, reg, row = ctx
    ptr = row["revenue"]["pointer"]
    answer = f"Revenue was 1,200,000 [[src:{ptr}]]."
    assert check_answer(answer, "", sb.evidence, reg, set(), c, "sara", {"finance"}).removed == []
    out = check_answer(answer, "", sb.evidence, reg, set(), c, "sara", set())  # left the finance group
    assert out.removed == [{"figure": "1,200,000", "reason": "source not verified"}]


def test_exempt_tokens(ctx):
    _, sb, _, _ = ctx
    text = (
        "Steps:\n1. Read the file\n2. Call the formula\n3. Report\n"
        "For Q3 and FY2026, as of 2026-10-31 (month 2026-10), the 3rd region; see "
        + next(iter(sb.evidence.files))
        + "."
    )
    out = check(ctx, text)
    assert out.removed == [], out.removed


def test_line_start_number_is_a_figure_unless_it_is_a_list_marker(ctx):
    out = check(ctx, "Revenue:\n1200000. That is all.")
    assert [r["figure"] for r in out.removed] == ["1200000"]
    assert check(ctx, "Plan:\n5. skip to five").removed  # a list must start at 1


@pytest.mark.parametrize(
    "answer",
    [
        "Totals:\n1 riyal per unit, unsourced.",  # no "." or ")" after the number: a figure, not a marker
        "Totals:\n1 2 3 are the counts.",
        "Codes:\n100. was the total",  # three digits is a figure, not list numbering
        "Steps:\n1.5 percent growth",  # a decimal is a figure
        "Steps:\n1.Revenue rose",  # no space after the "."
        "Steps:\n1: revenue rose",  # only "." and ")" mark a list item
        "Steps:\n1- revenue rose",
    ],
)
def test_list_marker_exemption_is_narrow(ctx, answer):
    """Only 1-2 digit numbers followed by "." or ")" and a space, counting 1, 2, 3 from 1, are exempt."""
    removed = [r["figure"] for r in check(ctx, answer).removed]
    assert removed and removed[0] in answer.split("\n")[1], answer
    assert answer.split("\n")[1].startswith(removed[0]), (answer, removed)


def test_list_numbering_stops_at_99(ctx):
    items = "".join(f"{n}. item\n" for n in range(1, 101))
    removed = [r["figure"] for r in check(ctx, "List:\n" + items).removed]
    assert removed == ["100"]


def test_invalid_date_is_not_exempt(ctx):
    out = check(ctx, "Closed on 2026-13-45.")
    assert out.removed


def test_question_figures_may_be_repeated(ctx):
    out = check(ctx, "Yes, it was above 1.2 million.", question="Was revenue above 1.2 million?")
    assert out.removed == []
    out = check(ctx, "Yes, it was above 1.3 million.", question="Was revenue above 1.2 million?")
    assert out.removed


def test_formula_tag_and_percent(ctx):
    _c, _sb, reg, _ = ctx
    rec = reg.call(
        "enterprise.net_margin",
        {"revenue": {"value": 1200000, "unit": "USD"}, "cost": {"value": 900000, "unit": "USD"}},
        "sara",
    )
    for figure in ("25%", "0.25", "twenty-five percent", "25 per cent"):
        out = check(ctx, f"Margin was {figure} [[calc:{rec.id}]].", call_ids={rec.id})
        assert out.removed == [], figure
    out = check(ctx, f"Margin was 25% [[calc:{rec.id}]].", call_ids=set())  # not this session's call
    assert out.removed == [{"figure": "25%", "reason": "source not verified"}]


@pytest.fixture
def small_cells(deployment):
    """A file whose cells hold small numbers (2.1, 3, 4.5), as a sheet stated in billions or millions would."""
    (deployment / "files" / "finance" / "scaled.csv").write_text("item,amount\nsales,2.1\nunits,3\nfleet,4.5\n")
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    rows = sb.read_rows(c.file_id_for("finance/scaled.csv"))["rows"]
    reg = FormulaRegistry()
    reg.load(FORMULAS)
    return c, sb, reg, {r["item"]["value"]: r["amount"]["pointer"] for r in rows}


@pytest.mark.parametrize(
    ("figure", "item"),
    [("2.1 billion", "sales"), ("2.1bn", "sales"), ("3 million", "units"), ("3M", "units"), ("4.5bn", "fleet")],
)
def test_scaled_figure_does_not_verify_against_its_bare_digits(small_cells, figure, item):
    c, sb, reg, ptrs = small_cells
    out = check_answer(f"It was {figure} [[src:{ptrs[item]}]].", "", sb.evidence, reg, set(), c, "sara", {"finance"})
    assert out.removed and "does not match" in out.removed[0]["reason"], (figure, out)


def test_scaled_figure_verifies_at_full_magnitude(deployment):
    (deployment / "files" / "finance" / "big.csv").write_text("item,amount\nsales,2100000000\nunits,3000000\n")
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    rows = {r["item"]["value"]: r["amount"]["pointer"] for r in sb.read_rows(c.file_id_for("finance/big.csv"))["rows"]}
    reg = FormulaRegistry()
    for figure, item in (("2.1 billion", "sales"), ("2.1bn", "sales"), ("3 million", "units"), ("3M", "units")):
        out = check_answer(
            f"It was {figure} [[src:{rows[item]}]].", "", sb.evidence, reg, set(), c, "sara", {"finance"}
        )
        assert out.removed == [], (figure, out)
    out = check_answer(
        f"It was 2.2 billion [[src:{rows['sales']}]].", "", sb.evidence, reg, set(), c, "sara", {"finance"}
    )
    assert out.removed


def test_spaced_single_letter_is_a_unit_not_a_scale(small_cells):
    c, sb, reg, ptrs = small_cells
    out = check_answer(
        f"The bay is 3 m [[src:{ptrs['units']}]] wide.", "", sb.evidence, reg, set(), c, "sara", {"finance"}
    )
    assert out.removed == []


@pytest.mark.parametrize(
    "answer",
    [
        "Totals\n7 units shipped",  # a bare number at a line start
        "Totals\n12. units shipped",  # numbered like a marker, but no list starts at 1
        "Steps:\n1. Read\n2. Call\n9. units shipped",  # breaks the 1, 2, 3 sequence
        "Steps:\n1. Read\n2.5 units shipped",  # a decimal is never a marker
        "Steps:\n1. Read\n2) Call\n2) 40 units",  # a repeated marker number, then a figure
    ],
)
def test_line_start_numbers_outside_a_list_sequence_are_verified(ctx, answer):
    out = check(ctx, answer)
    assert out.removed and all(r["reason"] == "no source" for r in out.removed), out


def test_a_number_inside_a_quoted_name_passes_with_its_own_tag_and_not_without(ctx):
    """What the standing rules tell the model to do with a name such as "Lot 7 - Earthworks": tag the number itself."""
    _, sb, _, _ = ctx
    pointer = next(iter(sb.evidence.values))
    sb.evidence.values[pointer] = "Lot 7 - Earthworks"
    assert check(ctx, f"The largest is Lot 7 [[src:{pointer}]] - Earthworks.").passed
    assert not check(ctx, "The largest is Lot 7 - Earthworks.").passed


# ---------- the model's own working and its assumptions ----------
def own_check(ctx, answer, expression, inputs, unit="", **more):
    """An answer of a turn that worked one thing out; OWN in it stands for the id of that calculation."""
    c, sb, reg, _ = ctx
    rec = reg.work_out(expression, {n: {"value": v, "unit": "m"} for n, v in inputs.items()}, unit, "sara", "src")
    text = answer.replace("OWN", rec.id)
    return rec, check_answer(text, "", sb.evidence, reg, {rec.id: rec}, c, "sara", {"finance"}, **more)


@pytest.mark.parametrize(
    ("expression", "inputs", "unit", "stated"),
    [("a * 1000", {"a": 2.5}, "mm", "2,500"), ("(a - b) / a", {"a": 80, "b": 60}, "ratio", "25%")],
)
def test_own_working_is_kept_and_marked_and_says_how(ctx, expression, inputs, unit, stated):
    rec, out = own_check(ctx, f"It is {stated} [[own:OWN]] here.", expression, inputs, unit)
    assert (out.text, out.removed) == (f"It is {stated} [1] (own working) here.", [])
    assert out.sources == [
        {
            "n": 1,
            "kind": "own_working",
            "call": rec.id,
            "expression": expression,
            "inputs": rec.inputs,
            "output": rec.output,
            "unit": unit,
            "rests_on": "src",
        }
    ]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("It is 2,501 [[own:OWN]].", "does not match its source value 2500.0"),
        ("It is 2,500 [[own:own_000000000000]].", "source not verified"),
        ("It is 2,500 [[calc:OWN]].", "source not verified"),  # never shown as a registered formula's result
        ("It is 2,500 [[assume:OWN]].", "source not verified"),
        ("It is 2,500.", "no source"),
    ],
)
def test_own_working_that_is_wrong_unknown_or_passed_off_is_removed(ctx, answer, reason):
    _, out = own_check(ctx, answer, "a * 1000", {"a": 2.5})
    assert [r["reason"] for r in out.removed] == [reason]
    assert "[figure removed]" in out.text


@pytest.mark.parametrize("inputs", [{"revenue": 100, "cost": 75}, {"revenue": 40, "cost": 30}])
def test_a_formulas_result_is_not_own_working(ctx, inputs):
    c, sb, reg, _ = ctx
    rec = reg.call("enterprise.net_margin", {n: {"value": v, "unit": "USD"} for n, v in inputs.items()}, "sara")
    out = check_answer(f"25% [[own:{rec.id}]]", "", sb.evidence, reg, {rec.id: rec}, c, "sara", {"finance"})
    assert [r["reason"] for r in out.removed] == ["source not verified"]


ASSUMED = {
    "assume_1": {"what": "usual waste", "value": 5, "unit": "%", "reason": "common practice"},
    "assume_2": {"what": "density of steel", "value": 7850, "unit": "kg/m3", "reason": "physics"},
}


@pytest.mark.parametrize(("ref", "stated"), [("assume_1", "5%"), ("assume_2", "7,850")])
def test_an_assumption_is_kept_and_marked_and_says_why(ctx, ref, stated):
    c, sb, reg, _ = ctx
    answer = f"Take {stated} [[assume:{ref}]] for it, so {stated} [[assume:{ref}]]."
    out = check_answer(answer, "", sb.evidence, reg, {}, c, "sara", {"finance"}, assumptions=ASSUMED)
    assert (out.text, out.removed) == (f"Take {stated} [1] (assumed) for it, so {stated} [1] (assumed).", [])
    assert out.sources == [{"n": 1, "kind": "assumption", "id": ref, **ASSUMED[ref]}]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ("Take 6% [[assume:assume_1]].", "does not match its source value 5"),
        ("Take 5% [[assume:assume_9]].", "source not verified"),
        ("Take 5% [[own:assume_1]].", "source not verified"),
        ("Take 5%.", "no source"),
    ],
)
def test_an_assumption_that_is_wrong_or_unknown_is_removed(ctx, answer, reason):
    c, sb, reg, _ = ctx
    out = check_answer(answer, "", sb.evidence, reg, {}, c, "sara", {"finance"}, assumptions=ASSUMED)
    assert [r["reason"] for r in out.removed] == [reason]
