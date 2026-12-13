"""Quantities written without digits (fractions, dozens, multipliers, Roman numerals) cannot pass unverified."""

import pytest

from kharness.exitchecks import find_figures

from .test_exitchecks import check, ctx  # noqa: F401 - ctx is a fixture

STATED = [
    ("Revenue fell by a quarter of the plan.", "a quarter"),
    ("Cost was ½ of the North total.", "½"),
    ("North grew 2½ times.", "2½"),
    ("About 3⁄4 of the cost is labour.", "3⁄4"),
    ("Half the sites closed.", "Half"),
    ("Spend was cut in half.", "half"),
    ("Two thirds of staff moved.", "Two thirds"),
    ("We shipped a dozen orders.", "a dozen"),
    ("They ordered three dozen units.", "three dozen"),
    ("Margin doubled in October.", "doubled"),
    ("The cost has halved.", "halved"),
    ("Revenue rose twice as fast.", "twice"),
    ("A threefold rise in claims.", "threefold"),
    ("Spend was XII million.", "XII million"),
    ("The fee is USD IV.", "USD IV"),
]


@pytest.mark.parametrize(("answer", "figure"), STATED)
def test_a_vague_quantity_is_removed(ctx, answer, figure):  # noqa: F811
    out = check(ctx, answer)
    assert [r["figure"] for r in out.removed] == [figure]
    assert "cannot be verified" in out.removed[0]["reason"] or out.removed[0]["reason"] == "no source"
    assert figure not in out.text


@pytest.mark.parametrize(("answer", "figure"), STATED[:6])
def test_a_vague_quantity_the_question_states_is_exempt(ctx, answer, figure):  # noqa: F811
    out = check(ctx, answer, question=f"Is it right that {answer[0].lower()}{answer[1:]}")
    assert out.removed == [] and figure in out.text


@pytest.mark.parametrize(
    "text",
    [
        "The first half of the year was quiet.",
        "A third party signed the contract.",
        "Revenue in one quarter only.",
        "The half-year report is due.",
        "On behalf of the board.",
        "Phase II starts after Schedule IV.",
        "Double-check the totals.",
    ],
)
def test_words_that_state_no_quantity_are_left_alone(text):
    assert find_figures(text) == []


@pytest.mark.parametrize(
    ("answer", "unverified"), [("Two thirds of the 1,200,000", "Two thirds"), ("½ of 900,000", "½")]
)
def test_a_vague_quantity_never_borrows_a_neighbours_source(ctx, answer, unverified):  # noqa: F811
    _, _, _, row = ctx
    out = check(ctx, f"{answer} [[src:{row['revenue']['pointer']}]] stayed.")
    assert unverified in [r["figure"] for r in out.removed]
