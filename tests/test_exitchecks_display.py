"""Percent-formatted cells, lakh/crore after a currency, ISO 4217 codes and the question-figure exemption."""

from __future__ import annotations

import openpyxl
import pytest

from kharness.catalogue import Catalogue, PermissionsManifest, is_percent_format
from kharness.exitchecks import check_answer, find_figures, in_question
from kharness.formulas import FormulaRegistry
from kharness.iso4217 import CODES
from kharness.sandbox import Sandbox

from .conftest import FORMULAS


def _catalogue(deployment):
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    reg = FormulaRegistry()
    reg.load(FORMULAS)
    return c, reg


def _check(c, sb, reg, answer, question=""):
    return check_answer(answer, question, sb.evidence, reg, set(), c, "sara", {"finance"})


# ---------------------------------------------------------------- 1. percent-formatted cells


@pytest.fixture
def pct_csv(deployment):
    (deployment / "files" / "finance" / "margins.csv").write_text(
        "region,Margin %,Growth (%),margin_pct\nnorth,12.5,3.1,25\n"
    )
    c, reg = _catalogue(deployment)
    sb = Sandbox(c, "sara", {"finance"})
    (row,) = sb.read_rows(c.file_id_for("finance/margins.csv"))["rows"]
    return c, sb, reg, row


def test_csv_header_percent_marker_reads_the_cell_in_percent_units(pct_csv):
    c, sb, reg, row = pct_csv
    margin = row["Margin %"]
    assert margin["value"] == 12.5 and "display" not in margin
    ptr = margin["pointer"]
    assert ptr not in sb.evidence.percent_format
    # the figure as shown in the file verifies
    assert _check(c, sb, reg, f"Margin was 12.5% [[src:{ptr}]].").removed == []
    assert _check(c, sb, reg, f"Margin was 12.5 percent [[src:{ptr}]].").removed == []
    # a figure 100x too large (the fraction reading) or 100x too small never verifies
    big = _check(c, sb, reg, f"Margin was 1250% [[src:{ptr}]].")
    assert big.removed and big.removed[0]["figure"] == "1250%"
    assert _check(c, sb, reg, f"Margin was 0.125% [[src:{ptr}]].").removed
    growth = row["Growth (%)"]["pointer"]
    assert _check(c, sb, reg, f"Growth 3.1% [[src:{growth}]].").removed == []
    assert _check(c, sb, reg, f"Growth 310% [[src:{growth}]].").removed


def test_xlsx_percent_header_without_percent_format_is_percent_units(deployment):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["region", "Margin %", "Share %"])
    ws.append(["north", 12.5, 0.25])
    ws["C2"].number_format = "0%"  # a percent number format: stores the fraction, shows 25%
    wb.save(deployment / "files" / "finance" / "hdr.xlsx")
    c, reg = _catalogue(deployment)
    sb = Sandbox(c, "sara", {"finance"})
    (row,) = sb.read_rows(c.file_id_for("finance/hdr.xlsx"))["rows"]
    units, share = row["Margin %"]["pointer"], row["Share %"]["pointer"]
    assert _check(c, sb, reg, f"Margin 12.5% [[src:{units}]].").removed == []
    assert _check(c, sb, reg, f"Margin 1250% [[src:{units}]].").removed
    assert _check(c, sb, reg, f"Share 25% [[src:{share}]].").removed == []
    assert _check(c, sb, reg, f"Share 0.25% [[src:{share}]].").removed


def test_a_header_naming_percent_without_the_marker_keeps_percent_points(pct_csv):
    c, sb, reg, row = pct_csv
    pts = row["margin_pct"]
    assert "display" not in pts and pts["pointer"] not in sb.evidence.percent_format
    assert _check(c, sb, reg, f"Margin 25% [[src:{pts['pointer']}]].").removed == []
    assert _check(c, sb, reg, f"Margin 2500% [[src:{pts['pointer']}]].").removed


def test_xlsx_percent_number_format_reads_the_cell_as_a_fraction(deployment):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Margins"
    ws.append(["region", "margin", "literal", "plain"])
    ws.append(["north", 0.25, 0.25, 0.25])
    ws["B2"].number_format = "0.0%"
    ws["C2"].number_format = '0.00"%"'  # a quoted % is a literal character: no scaling
    wb.save(deployment / "files" / "finance" / "margins.xlsx")
    c, reg = _catalogue(deployment)
    sb = Sandbox(c, "sara", {"finance"})
    (row,) = sb.read_rows(c.file_id_for("finance/margins.xlsx"))["rows"]
    pct, literal, plain = (row[k]["pointer"] for k in ("margin", "literal", "plain"))
    assert row["margin"]["display"] == "percent" and "display" not in row["literal"]
    assert _check(c, sb, reg, f"Margin 25% [[src:{pct}]].").removed == []
    assert _check(c, sb, reg, f"Margin 0.25% [[src:{pct}]].").removed
    assert _check(c, sb, reg, f"Margin 25 [[src:{pct}]].").removed
    # a cell with no percent display is read as written
    assert _check(c, sb, reg, f"Value 0.25 [[src:{plain}]].").removed == []
    assert _check(c, sb, reg, f"Value 25% [[src:{plain}]].").removed
    assert _check(c, sb, reg, f"Value 25% [[src:{literal}]].").removed


@pytest.mark.parametrize(
    ("fmt", "percent"),
    [("0%", True), ("0.00%", True), ("#,##0.0%", True), ("General", False), ('0"%"', False), ("0\\%", False)],
)
def test_percent_number_formats(fmt, percent):
    assert is_percent_format(fmt) is percent


# ---------------------------------------------------------------- 2. lakh and crore after a currency


@pytest.fixture
def money(deployment):
    (deployment / "files" / "finance" / "money.csv").write_text(
        "item,amount\nlakh,500000\nbare,5\ncrore,20000000\nbig,5000000\n"
    )
    c, reg = _catalogue(deployment)
    sb = Sandbox(c, "sara", {"finance"})
    ptr = {r["item"]["value"]: r["amount"]["pointer"] for r in sb.read_rows(c.file_id_for("finance/money.csv"))["rows"]}
    return c, sb, reg, ptr


@pytest.mark.parametrize(
    "figure", ["INR 5 L", "₹5L", "₹ 5 L", "INR 5L", "INR 5 Lakh", "INR 5 lac", "₹5 Lacs", "5 L INR"]
)
def test_l_after_a_currency_is_lakh(money, figure):
    c, sb, reg, ptr = money
    assert _check(c, sb, reg, f"Cost {figure} [[src:{ptr['lakh']}]].").removed == [], figure
    assert _check(c, sb, reg, f"Cost {figure} [[src:{ptr['bare']}]].").removed, figure


@pytest.mark.parametrize("figure", ["INR 2 Cr", "₹2Cr", "INR 2 cr", "₹2 crore"])
def test_cr_after_a_currency_is_crore(money, figure):
    c, sb, reg, ptr = money
    assert _check(c, sb, reg, f"Cost {figure} [[src:{ptr['crore']}]].").removed == [], figure


@pytest.mark.parametrize("figure", ["5L", "5 Cr", "5 lac"])
def test_lakh_letters_without_a_currency_fail_closed(money, figure):
    c, sb, reg, ptr = money
    for item in ("lakh", "bare"):
        out = _check(c, sb, reg, f"It was {figure} [[src:{ptr[item]}]].")
        assert out.removed and out.removed[0]["reason"].startswith("cannot be verified"), (figure, item)


def test_spaced_l_without_a_currency_is_litres(money):
    c, sb, reg, ptr = money
    (fig,) = find_figures("5 L")
    assert fig.scale is None and fig.unit == "L"
    assert _check(c, sb, reg, f"Tank holds 5 L [[src:{ptr['bare']}]].").removed == []


# ---------------------------------------------------------------- 4. ISO 4217 codes only


def test_iso_list_ships_with_the_package():
    assert {"USD", "EUR", "SAR", "INR", "AED"} <= CODES and "ABC" not in CODES and "XXX" not in CODES
    assert all(len(c) == 3 and c.isupper() for c in CODES)


def test_identifier_is_not_a_currency_with_a_negative_figure():
    (fig,) = find_figures("ticket ABC-123 is open")
    assert fig.base == 123 and fig.unit is None and fig.text == "ABC-123"
    (usd,) = find_figures("USD-5")
    assert usd.base == -5 and usd.unit == "USD"
    (spaced,) = find_figures("ABC 5m")  # ABC is no currency: the glued m stays ambiguous
    assert spaced.unverifiable and spaced.scale is None
    (real,) = find_figures("SAR 5m")
    assert real.scale == 1e6 and real.unit == "SAR"


@pytest.mark.parametrize(
    ("figure", "item", "code"),
    [("2 Cr INR", "crore", "INR"), ("5 lacs INR", "lakh", "INR"), ("5m SAR", "big", "SAR")],
)
def test_currency_code_after_a_scaled_figure_must_be_iso_4217(money, figure, item, code):
    """A code written after the figure makes it a currency only when it is an ISO 4217 code: the same scaled figure
    followed by a code that is not one (QQQ, ABC, XYZ) has no currency, so its scale stays unknown and it fails."""
    c, sb, reg, ptr = money
    (fig,) = find_figures(figure)
    assert fig.unit == code and fig.scale and not fig.unverifiable
    assert _check(c, sb, reg, f"Cost {figure} [[src:{ptr[item]}]].").removed == []
    for fake in ("QQQ", "ABC", "XYZ"):
        assert fake not in CODES
        bad_text = figure.replace(code, fake)
        (bad,) = find_figures(bad_text)
        assert bad.unit is None and bad.scale is None and bad.unverifiable, bad_text
        out = _check(c, sb, reg, f"Cost {bad_text} [[src:{ptr[item]}]].")
        assert out.removed and out.removed[0]["reason"].startswith("cannot be verified:"), bad_text


def test_identifier_from_the_question_is_exempt(money):
    c, sb, reg, _ = money
    out = _check(c, sb, reg, "Ticket ABC-123 is still open.", question="What is the status of ABC-123?")
    assert out.removed == []
    assert _check(c, sb, reg, "Ticket ABC-123 is still open.").removed


# ---------------------------------------------------------------- 3. the question-figure exemption


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("How are the 5 projects doing?", "All 5 sites are on schedule."),
        ("We sold 1,200 units.", "Revenue came from 1,200 SAR of sales."),
        ("Is 1,200 SAR the price?", "Yes, 1,200 is the price."),
        ("Is the budget 2.1 billion?", "The budget is 2,100,000,000."),
        ("Is the budget SAR 2.1 billion?", "The budget is SAR 2,100,000,000."),
        ("Did margin reach 25%?", "It reached 25."),
        ("Five regions report.", "There are 5 regions."),
        ("Is it 5 Cr?", "It is 5 Cr."),
    ],
)
def test_question_figure_is_exempt(money, question, answer):
    c, sb, reg, _ = money
    assert _check(c, sb, reg, answer, question=question).removed == [], (question, answer)


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("Is 1,200 USD the price?", "It is 1,200 SAR."),  # both carry a currency: they must be the same
        ("Is it 5 kg?", "It is 5 km."),  # both carry a unit
        ("How are the 5 projects doing?", "There are 5 million sites."),  # same digits, another magnitude
        ("Did margin reach 25%?", "It reached 0.25."),  # another number
        ("Is it 5?", "It is 5 Cr."),  # magnitude unknown: not the question's figure
        ("Is it 5?", "It is -5."),
    ],
)
def test_question_figure_exemption_needs_value_magnitude_and_matching_units(money, question, answer):
    c, sb, reg, _ = money
    assert _check(c, sb, reg, answer, question=question).removed, (question, answer)


def test_in_question_reads_value_and_units():
    (q,) = find_figures("5 projects")
    (a,) = find_figures("5 sites")
    assert q.noun and a.noun and in_question(a, [q])
    (sar,) = find_figures("1,200 SAR")
    (units,) = find_figures("1,200 units")
    (usd,) = find_figures("USD 1,200")
    assert sar.unit == "SAR" and units.unit is None and usd.unit == "USD"
    assert in_question(sar, [units]) and in_question(units, [sar]) and not in_question(sar, [usd])
    (mil,) = find_figures("5 mil")  # a scale-like abbreviation is never a plain noun
    assert not mil.noun and not in_question(mil, [find_figures("5")[0]])
