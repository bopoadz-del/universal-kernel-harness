"""The model loop's guards: budgets, fail-closed scope check, tool-argument validation, rules version."""

import json

import pytest

from kharness.orchestrator import STANDING_RULES, TOOL_SPECS, Budgets, rules_version, validate_arguments

from .conftest import make_harness
from .test_end_to_end import FID, SCOPE_OK

LOOP = [("list_files", {})]


def test_token_budget_stops_the_loop(deployment):
    # every scripted call costs 15 tokens: scope (15) + round 1 (30) is over a 20-token budget
    h, main, _ = make_harness(deployment, [SCOPE_OK, LOOP, "Stopped early.", LOOP], budgets=Budgets(max_tokens=20))
    r = h.ask(h.settings.users["sara"], "Loop", "c1")
    assert r.answer == "Stopped early."
    assert len(main.seen) == 3 and main.seen[-1]["tools"] == []  # scope, one tool round, the forced final answer


def test_time_budget_stops_the_loop(deployment):
    h, main, _ = make_harness(deployment, [SCOPE_OK, LOOP, LOOP, "Out of time.", LOOP], budgets=Budgets(max_seconds=5))
    s = h.session(h.settings.users["sara"])
    ticks = iter([0, 1, 2, 100, 100, 100, 100])
    s.clock = lambda: next(ticks)
    r = s.ask("Loop")
    assert r.answer == "Out of time." and len(main.seen) == 4


def test_worker_respects_the_budget(deployment):
    orch = [SCOPE_OK, [("spawn_workers", {"tasks": [{"task": "x", "file_ids": [FID]}]})], "Done."]
    h, _, w = make_harness(deployment, orch, [LOOP] * 5, budgets=Budgets(max_tokens=40))
    r = h.ask(h.settings.users["sara"], "Spread out", "c1")
    result = json.loads(r.trace[-1]["result"])["results"][0]
    # the worker had five more rounds scripted; the shared budget stopped it after one
    assert "budget" in result["missing"][0] and len(w.seen) == 1


@pytest.mark.parametrize("replies", [["maybe", "still not json"], ['{"in_scope": "yes"}', "{}"]])
def test_scope_check_fails_closed(deployment, replies):
    h, main, _ = make_harness(deployment, replies)
    r = h.ask(h.settings.users["sara"], "What was revenue?", "c1")
    assert r.declined and "not answered" in r.answer and len(main.seen) == 2
    assert h.audit.tail(1)[0]["record"]["declined"] is True


def test_scope_check_retry_then_answer(deployment):
    h, _main, _ = make_harness(deployment, ["sure thing", SCOPE_OK, "No figures here."])
    r = h.ask(h.settings.users["sara"], "What is in the files?", "c1")
    assert not r.declined and r.answer == "No figures here."


@pytest.mark.parametrize(
    ("tool", "args", "needle"),
    [
        ("call_formula", {"name": "enterprise.net_margin", "inputs": [1, 2]}, "inputs must be a JSON object"),
        ("read_rows", {"file_id": FID, "where": ["region", "North"]}, "where must be a JSON object"),
        ("read_rows", {"file_id": FID, "limit": "5"}, "limit must be a JSON integer"),
        ("read_rows", {"file_id": 7}, "file_id must be a JSON string"),
        ("grep", {"pattern": "x", "file_ids": "abc"}, "file_ids must be a JSON array"),
        ("grep", {"pattern": "x", "evil": 1}, "evil is not a known argument"),
        ("read_span", {}, "file_id is required"),
        ("spawn_workers", {"tasks": ["read everything"]}, "tasks[0] must be a JSON object"),
        ("list_files", {"_not_an_object": [1]}, "not a known argument"),
        ("call_formula", {"name": "enterprise.net_margin", "inputs": {"revenue": 5}}, "{value, unit}"),
        (
            "propose_kernel",
            {"name": "k", "purpose": "p", "when_to_use": "w", "steps": ["s"], "examples": [{}]},
            "malformed kernel draft",
        ),
    ],
)
def test_malformed_tool_arguments_return_an_error_to_the_model(deployment, tool, args, needle):
    h, _, _ = make_harness(deployment, [SCOPE_OK, [(tool, args)], "Could not do it."])
    r = h.ask(h.settings.users["sara"], "Try it", "c1")
    result = json.loads(r.trace[0]["result"])
    assert r.trace[0]["ok"] is False and needle in result["error"], result


def test_validate_arguments_accepts_good_calls():
    assert validate_arguments(TOOL_SPECS["read_rows"].parameters, {"file_id": "f", "limit": 3, "where": {"a": 1}}) == []
    assert validate_arguments(TOOL_SPECS["read_rows"].parameters, {"file_id": "f", "limit": True}) != []


def test_standing_rules_version_is_a_hash_of_the_rules_text(deployment):
    h, _, _ = make_harness(deployment, [])
    v = h.versions()["standing_rules"]
    assert v == rules_version("Enterprise", "finance and operations work") and v.startswith("sha256:") and v != "v1"
    assert rules_version("Enterprise", "other scope") != v
    import kharness.orchestrator as o

    original = o.STANDING_RULES
    try:
        o.STANDING_RULES = STANDING_RULES + "\n7. A new rule."
        assert rules_version("Enterprise", "finance and operations work") != v
    finally:
        o.STANDING_RULES = original
