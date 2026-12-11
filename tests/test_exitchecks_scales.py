"""Scale words, fail-closed unknown words, ratio/percent readings and the exact matching tolerance."""

from __future__ import annotations

import pytest

from kharness.catalogue import Catalogue, PermissionsManifest
from kharness.exitchecks import check_answer, figure_matches, find_figures
from kharness.formulas import FormulaRegistry
from kharness.sandbox import Sandbox

from .conftest import FORMULAS

AMOUNTS = {
    "bare": 5,
    "thousand": 5_000,
    "lakh": 500_000,
    "million": 5_000_000,
    "crore": 50_000_000,
    "billion": 5_000_000_000,
    "trillion": 5_000_000_000_000,
}


@pytest.fixture
def cells(deployment):
    rows = "".join(f"{k},{v}\n" for k, v in AMOUNTS.items())
    (deployment / "files" / "finance" / "amounts.csv").write_text("item,amount\n" + rows)
    (deployment / "files" / "finance" / "shares.csv").write_text(
        "item,margin_ratio,margin_pct,amount\nnorth,0.25,25,0.25\n"
    )
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    sb = Sandbox(c, "sara", {"finance"})
    ptr = {
        r["item"]["value"]: r["amount"]["pointer"] for r in sb.read_rows(c.file_id_for("finance/amounts.csv"))["rows"]
    }
    (share,) = sb.read_rows(c.file_id_for("finance/shares.csv"))["rows"]
    for col in ("margin_ratio", "margin_pct", "amount"):
        ptr[col] = share[col]["pointer"]
    reg = FormulaRegistry()
    reg.load(FORMULAS)
    return c, sb, reg, ptr


def run(cells, answer, call_ids=frozenset()):
    c, sb, reg, _ = cells
    return check_answer(answer, "", sb.evidence, reg, set(call_ids), c, "sara", {"finance"})


SCALED = [
    ("5 thousand", "thousand"),
    ("5 thousands", "thousand"),
    ("5k", "thousand"),
    ("5K", "thousand"),
    ("5 lakh", "lakh"),
    ("5 lakhs", "lakh"),
    ("5 million", "million"),
    ("5 millions", "million"),
    ("5mn", "million"),
    ("5 mln", "million"),
    ("5mln", "million"),
    ("5 MLN", "million"),
    ("5 mio", "million"),
    ("5 Mio", "million"),
    ("5M", "million"),
    ("USD 5MM", "million"),
    ("$5MM", "million"),
    ("5MM USD", "million"),
    ("$5m", "million"),
    ("SAR 5 M", "million"),
    ("5 crore", "crore"),
    ("5 crores", "crore"),
    ("5 billion", "billion"),
    ("5 billions", "billion"),
    ("5bn", "billion"),
    ("5 bln", "billion"),
    ("5bln", "billion"),
    ("5B", "billion"),
    ("$5b", "billion"),
    ("5 trillion", "trillion"),
    ("5 trillions", "trillion"),
    ("5tn", "trillion"),
    ("five lakh", "lakh"),
    ("five crore", "crore"),
    ("five thousands", "thousand"),
]


@pytest.mark.parametrize(("figure", "item"), SCALED)
def test_every_scale_spelling_matches_only_its_full_magnitude(cells, figure, item):
    _, _, _, ptr = cells
    assert run(cells, f"It was {figure} [[src:{ptr[item]}]].").removed == [], figure
    out = run(cells, f"It was {figure} [[src:{ptr['bare']}]].")
    assert out.removed and "does not match" in out.removed[0]["reason"], (figure, out.removed)


@pytest.mark.parametrize(
    "figure",
    [
        "5MM",  # MM with no currency: ambiguous
        "5 MM",
        "5m",  # glued m: million or metres
        "5b",
        "5 b",
        "5 K",  # a spaced single letter is a scale only next to a currency
        "5 M",
        "5 Cr",
        "5 Lacs",
        "5 grand",
        "5 apples",
        "5xyz",
        "five regions",
    ],
)
def test_unknown_word_next_to_a_figure_fails_closed(cells, figure):
    _, _, _, ptr = cells
    for item in AMOUNTS:  # matches nothing, not even its bare digits
        out = run(cells, f"It was {figure} [[src:{ptr[item]}]].")
        assert out.removed and out.removed[0]["reason"].startswith("cannot be verified"), (figure, item, out)
    (fig,) = find_figures(figure)
    assert fig.unverifiable and not figure_matches(fig, 5) and not figure_matches(fig, "5")


@pytest.mark.parametrize(
    "answer",
    [
        "It was 5 [[src:{p}]].",
        "It was 5 SAR [[src:{p}]].",
        "It was SAR 5 [[src:{p}]].",
        "It was 5 units [[src:{p}]].",
        "It was 5 m [[src:{p}]] wide.",  # spaced m is metres
        "It was 5 mm [[src:{p}]] thick.",  # lower-case mm is millimetres, never millions
        "It was 5 in total [[src:{p}]].",  # a plain word that cannot be a scale
        "It was 5 for the year [[src:{p}]].",
    ],
)
def test_known_units_and_plain_words_read_the_figure_as_written(cells, answer):
    _, _, _, ptr = cells
    assert run(cells, answer.format(p=ptr["bare"])).removed == [], answer


def test_untagged_figure_with_unknown_word_still_reports_no_source(cells):
    out = run(cells, "It was 5 Cr last year.")
    assert out.removed == [{"figure": "5 Cr", "reason": "no source"}]


def _margin_call(reg):
    return reg.call(
        "enterprise.net_margin",
        {"revenue": {"value": 1200000, "unit": "SAR"}, "cost": {"value": 900000, "unit": "SAR"}},
        "sara",
    )


def test_ratio_formula_result_has_exactly_one_percent_reading(cells):
    _, _, reg, _ = cells
    rec = _margin_call(reg)  # unit "ratio", output 0.25
    assert rec.unit == "ratio" and rec.output == 0.25
    for ok in ("25%", "25.0%", "25 percent", "0.25", "twenty-five percent"):
        assert run(cells, f"Margin {ok} [[calc:{rec.id}]].", {rec.id}).removed == [], ok
    for bad in ("0.25%", "0.25 percent", "25"):  # 100x too small as a percent; or a bare 25 for 0.25
        out = run(cells, f"Margin {bad} [[calc:{rec.id}]].", {rec.id})
        assert out.removed and "does not match" in out.removed[0]["reason"], bad


def test_percent_of_a_value_in_another_unit_never_matches(cells):
    _, _, reg, _ = cells
    reg.load(
        [
            {
                "name": "total",
                "namespace": "enterprise",
                "quantity": "total",
                "unit": "SAR",
                "inputs": [{"name": "a", "unit": "SAR"}],
                "expression": "a",
                "tests": [{"inputs": {"a": 25}, "expected": 25}],
                "author": "finance",
            }
        ]
    )
    rec = reg.call("enterprise.total", {"a": {"value": 25, "unit": "SAR"}}, "sara")
    assert run(cells, f"Total 25 [[calc:{rec.id}]].", {rec.id}).removed == []
    assert run(cells, f"Total 25% [[calc:{rec.id}]].", {rec.id}).removed


def test_ratio_and_percent_columns(cells):
    _, _, _, ptr = cells
    ratio, pct, plain = ptr["margin_ratio"], ptr["margin_pct"], ptr["amount"]
    # a cell in a ratio column (header names a ratio): 0.25 is "25%" or "0.25", never "0.25%" or "25"
    assert run(cells, f"Margin 25% [[src:{ratio}]].").removed == []
    assert run(cells, f"Margin 0.25 [[src:{ratio}]].").removed == []
    assert run(cells, f"Margin 0.25% [[src:{ratio}]].").removed
    assert run(cells, f"Margin 25 [[src:{ratio}]].").removed
    # a percent column holds 25 for 25%
    assert run(cells, f"Margin 25% [[src:{pct}]].").removed == []
    assert run(cells, f"Margin 2500% [[src:{pct}]].").removed
    assert run(cells, f"Margin 0.25 [[src:{pct}]].").removed
    # a column of unknown unit is read as written, once: 0.25 is "0.25" (or "0.25%"), never "25%"
    assert run(cells, f"Value 0.25 [[src:{plain}]].").removed == []
    assert run(cells, f"Value 25% [[src:{plain}]].").removed


def test_figure_matches_takes_a_single_reading_per_unit():
    (pct,) = find_figures("25%")
    (small,) = find_figures("0.25%")
    (bare,) = find_figures("25")
    assert figure_matches(pct, 0.25, "ratio") and not figure_matches(pct, 25, "ratio")
    assert figure_matches(small, 0.0025, "ratio") and not figure_matches(small, 0.25, "ratio")
    assert figure_matches(bare, 25, "ratio") and not figure_matches(bare, 0.25, "ratio")
    assert figure_matches(pct, 25, "percent") and not figure_matches(pct, 0.25, "percent")
    assert figure_matches(pct, 25, "margin %") and not figure_matches(pct, 0.25, "margin %")
    assert not figure_matches(pct, 25, "SAR") and not figure_matches(pct, 0.25, "SAR")
    assert figure_matches(pct, 25, None) and not figure_matches(pct, 0.25, None)


@pytest.mark.parametrize(
    ("figure", "unit", "inside", "outside"),
    [
        # half a unit of the last written digit, exactly: 25.4% covers ratio values [0.2535, 0.2545]
        ("25.4%", "ratio", [0.25449, 0.2540, 0.25351], [0.25451, 0.25349, 0.2556]),
        ("25%", "ratio", [0.2549, 0.2451], [0.2551, 0.2449]),
        ("25.4%", "percent", [25.449, 25.351], [25.451, 25.349]),
        ("1200", None, [1200.49, 1199.51], [1200.51, 1199.49]),
        ("1.25", None, [1.2549, 1.2451], [1.2551, 1.2449]),
        ("1.2M", None, [1_249_999, 1_150_001], [1_250_002, 1_149_998]),
    ],
)
def test_matching_tolerance_is_exactly_half_the_last_digit(figure, unit, inside, outside):
    (fig,) = find_figures(figure)
    for v in inside:
        assert figure_matches(fig, v, unit), (figure, v)
    for v in outside:
        assert not figure_matches(fig, v, unit), (figure, v)
