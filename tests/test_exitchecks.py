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
    row = sb.read_rows(fid, where={"region": "Riyadh"})["rows"][0]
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
    ptr = row["revenue_sar"]["pointer"]
    for figure in ("1.2M", "1.2 million", "SAR1,200,000", "1,200k", "one million two hundred thousand", "1.2e6"):
        out = check(ctx, f"Revenue was {figure} [[src:{ptr}]].")
        assert out.removed == [] and "[1]" in out.text, (figure, out)
    out = check(ctx, f"Revenue was 1.3M [[src:{ptr}]].")
    assert out.removed and "does not match" in out.removed[0]["reason"]


def test_negative_figure_does_not_match_positive_source(ctx):
    _, _, _, row = ctx
    out = check(ctx, f"Revenue fell by -1,200,000 [[src:{row['revenue_sar']['pointer']}]].")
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
    ptr = row["revenue_sar"]["pointer"]
    table = f"| region | revenue | source |\n| Riyadh | 1,200,000 | see the sales file, column C [[src:{ptr}]] |"
    out = check(ctx, table)
    assert [r["figure"] for r in out.removed] == ["1,200,000"]
    near = check(ctx, f"| Riyadh | 1,200,000 | [[src:{ptr}]] |")
    assert near.removed == []


def test_second_figure_cannot_share_a_tag(ctx):
    _, _, _, row = ctx
    out = check(ctx, f"Revenue 999 and 1,200,000 [[src:{row['revenue_sar']['pointer']}]].")
    assert [r["figure"] for r in out.removed] == ["999"]


def test_figures_inside_an_unverified_tag_never_reach_the_answer(ctx):
    out = check(ctx, "Total [[src:f_fake@1:Sheet1!B2 1,000,000]] as noted.")
    assert "1,000,000" not in out.text and "f_fake" not in out.text


def test_exit_check_rechecks_readability(ctx, deployment):
    """A value the user saw earlier is not a source once the user can no longer read its file."""
    c, sb, reg, row = ctx
    ptr = row["revenue_sar"]["pointer"]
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
        {"revenue": {"value": 1200000, "unit": "SAR"}, "cost": {"value": 900000, "unit": "SAR"}},
        "sara",
    )
    for figure in ("25%", "0.25", "twenty-five percent", "25 per cent"):
        out = check(ctx, f"Margin was {figure} [[calc:{rec.id}]].", call_ids={rec.id})
        assert out.removed == [], figure
    out = check(ctx, f"Margin was 25% [[calc:{rec.id}]].", call_ids=set())  # not this session's call
    assert out.removed == [{"figure": "25%", "reason": "source not verified"}]
