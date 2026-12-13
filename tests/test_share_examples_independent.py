"""The share-of-total examples are checked against the workbook's raw cells by a separate arithmetic path.

The pack builder computes each expected share with the harness's own formula registry. Here the amounts and the
total are read straight from the workbook with openpyxl (by column header, not through kharness's parser) and each
share is computed as an exact fraction, so an error in the builder's data path or in the formula is caught rather
than repeated.
"""

import json
from fractions import Fraction
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "example" / "data"
GRAND_LABEL = "Summary: total after adjustments"  # the Totals sheet's row label (example/data/SOURCE.md)


def _sheet(ws) -> list[dict[str, object]]:
    rows = list(ws.iter_rows(values_only=True))
    header = [str(h) for h in rows[0]]
    return [dict(zip(header, r, strict=True)) for r in rows[1:]]


@pytest.fixture(scope="module")
def raw() -> tuple[list[tuple[int, Fraction]], Fraction]:
    wb = openpyxl.load_workbook(DATA / "files" / "boq" / "boq.xlsx", read_only=True, data_only=True)
    try:
        bills = [
            (int(r["bill"]), Fraction(repr(r["summary_amount_aed"])))
            for r in _sheet(wb["Bills"])
            if isinstance(r["summary_amount_aed"], int | float)
        ]
        (grand,) = [Fraction(repr(r["amount_aed"])) for r in _sheet(wb["Totals"]) if r["label"] == GRAND_LABEL]
    finally:
        wb.close()
    bills.sort(key=lambda b: (-b[1], b[0]))
    return bills, grand


def _check(examples: list[dict], bills: list[tuple[int, Fraction]], grand: Fraction) -> None:
    assert len(examples) >= 2
    for ex, (_, amount) in zip(examples, bills, strict=False):
        assert Fraction(repr(ex["inputs"]["amount"])) == amount
        assert Fraction(repr(ex["inputs"]["total"])) == grand
        exact = amount / grand
        assert abs(Fraction(repr(ex["expected"])) - exact) <= exact * Fraction(1, 10**12), (ex, float(exact))


def test_kernel_share_examples_match_the_raw_cells(raw):
    bills, grand = raw
    kernel = json.loads((DATA / "kernels" / "enterprise" / "boq_share_of_total.json").read_text())
    _check(kernel["examples"], bills, grand)


def test_formula_share_tests_match_the_raw_cells(raw):
    bills, grand = raw
    (formula,) = [f for f in json.loads((DATA / "formulas.json").read_text()) if f["name"] == "share_of_total"]
    _check(formula["tests"], bills, grand)


def test_share_question_matches_the_raw_cells(raw):
    bills, grand = raw
    questions = json.loads((ROOT / "example" / "questions.json").read_text())["questions"]
    shares = [q for q in questions if q["id"].startswith("share-bill-")]
    assert len(shares) >= 2
    by_bill = dict(bills)
    for q in shares:
        bill = int(q["id"].removeprefix("share-bill-"))
        percent = by_bill[bill] / grand * 100
        assert q["expect"]["figures"] == [f"{round(percent, 1):.1f}%"]
