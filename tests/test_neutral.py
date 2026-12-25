"""The harness belongs to no field: what a model reads of it names no trade. A field's words come with the company's
own files and with the teaching loaded for it."""

import ast
import re
from pathlib import Path

import pytest

import kharness
from kharness.company import SCOPE
from kharness.orchestrator import (
    HOW_TO_READ_A_KERNEL,
    SCOPE_PROMPT,
    SCOPE_RETRY,
    TOOL_SPECS,
    WORKER_BRIEF,
    standing_rules_text,
)

PACKAGE = Path(kharness.__file__).parent
TRADES = re.compile(
    r"\b(construct\w*|contractors?|subcontract\w*|bills? of quantit\w+|boq|concrete|rebar|scaffold\w*|cranes?|tenders?"
    r"|technical|project|activity|clinic\w*|patients?|medic\w+|hospitals?|doses?|hotels?|guests?|bookings?|restaurants?"
    r"|insur\w+|premiums?|banks?|loans?|finance|financial|retail\w*|shops?|warehouses?|tenants?|leases?|airlines?|rail\w*"
    r"|factory|factories|crops?|legal|law|pupils?|students?)\b",
    re.I,
)


def prompts(path):
    """The texts of a module that speak to a model: they say "you" or "reply with"."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    words = (n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
    return [w for w in words if len(w) > 60 and re.search(r"\byou\b|\byour\b|reply with", w, re.I)]


@pytest.mark.parametrize("company", ["Enterprise", "Another company"])
def test_the_rules_every_turn_runs_under_name_no_trade(company):
    text = "\n".join(
        [standing_rules_text(company, SCOPE), WORKER_BRIEF, SCOPE_PROMPT, SCOPE_RETRY, HOW_TO_READ_A_KERNEL]
    )
    assert TRADES.findall(text) == []


@pytest.mark.parametrize("name", sorted(TOOL_SPECS))
def test_a_tool_is_described_without_a_trade(name):
    assert TRADES.findall(f"{TOOL_SPECS[name].description} {TOOL_SPECS[name].parameters}") == []


@pytest.mark.parametrize("path", sorted(PACKAGE.rglob("*.py")), ids=lambda p: p.name)
def test_no_other_prompt_names_a_trade(path):
    assert [(w, text[:80]) for text in prompts(path) for w in TRADES.findall(text)] == []


@pytest.mark.parametrize("text", ["Reply with the finance question.", "You read one zone of a technical drawing."])
def test_the_words_that_stood_here_would_be_found(text):
    assert TRADES.findall(text)
