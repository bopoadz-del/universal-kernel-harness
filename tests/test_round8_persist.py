"""Round 8, H14: formula drafts survive a restart. H13: the shipped model prices match the documented price list."""

import json
import re
from pathlib import Path

import pytest

from kharness.formulas import Formula, FormulaInput, FormulaTest
from kharness.state import CorruptStateError

from .conftest import make_harness

ROOT = Path(__file__).resolve().parent.parent


def _formula(name, author, expr, expected):
    return Formula(
        name,
        f"user.{author}",
        name,
        "ratio",
        [FormulaInput("a", "USD", 0), FormulaInput("b", "USD", 0)],
        expr,
        [FormulaTest({"a": 4, "b": 2}, expected)],
        author,
    )


@pytest.mark.parametrize(
    "staged",
    [[("sara", "share", "b / a", 0.5)], [("sara", "share", "b / a", 0.5), ("omar", "gap", "(a - b) / a", 0.5)]],
)
def test_drafts_survive_a_restart_and_approval_clears_them(deployment, staged):
    h, _, _ = make_harness(deployment, [])
    ids = {
        h.stage_formula(owner, _formula(name, owner, expr, want)): (owner, name) for owner, name, expr, want in staged
    }
    again, _, _ = make_harness(deployment, [])  # a new process on the same state dir
    assert {d: (o, f.name) for d, (o, f) in again.drafts.items()} == ids
    first, (owner, _name) = next(iter(ids.items()))
    again.approve_formula_draft(again.settings.users[owner], first)
    third, _, _ = make_harness(deployment, [])
    assert set(third.drafts) == set(ids) - {first}


@pytest.mark.parametrize("bad", ['{"schema_version": 2, "kind": "drafts", "items": [{"owner": "x"}]}', "not json"])
def test_a_corrupt_drafts_file_stops_boot_unless_a_reset_is_allowed(deployment, bad):
    h, _, _ = make_harness(deployment, [])
    (h.state_dir / "drafts.json").write_text(bad)
    with pytest.raises(CorruptStateError):
        make_harness(deployment, [])
    reset, _, _ = make_harness(deployment, [], allow_state_reset=True)
    assert reset.drafts == {}


def _documented_prices():
    """The price table in the README: | `model` | input USD/Mtok | output USD/Mtok | ..."""
    rows = re.findall(r"^\|\s*`([^`]+)`\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)\s*\|", (ROOT / "README.md").read_text(), re.M)
    return {m: (float(i), float(o)) for m, i, o in rows}


@pytest.mark.parametrize("config", ["deploy/harness.json", "example/harness.json"])
def test_shipped_prices_match_the_documented_price_list(config):
    documented = _documented_prices()
    priced = [m for m in json.loads((ROOT / config).read_text())["models"] if m.get("input_cost_per_mtok")]
    assert priced, f"{config} prices no model"
    for m in priced:
        assert m["model"] in documented, f"{m['model']} in {config} has no row in the README price list"
        assert (m["input_cost_per_mtok"], m["output_cost_per_mtok"]) == documented[m["model"]], m["model"]
