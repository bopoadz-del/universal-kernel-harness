"""Hardening: bounded regex search, bounded arithmetic, deep expressions, seeds, strict config, provider failures,
conversation history limits, the per-turn time budget, and the single-sourced version."""

import importlib.metadata
import json
import logging
import time
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kharness import __version__
from kharness.api import create_app
from kharness.catalogue import Catalogue, PermissionsManifest
from kharness.config import ConfigError, parse_config
from kharness.formulas import FormulaError, FormulaRegistry, formula_from_draft
from kharness.harness import Limits, SeedError, hash_token, load_config
from kharness.history import ConversationStore
from kharness.orchestrator import FINAL_NUDGE, Budgets, Session
from kharness.router import ModelProfile, ModelRouter
from kharness.sandbox import MAX_PATTERN_CHARS, Sandbox, SandboxError
from kharness.types import ProviderError

from .conftest import FORMULAS, OWNER_USERS, make_harness
from .test_end_to_end import FID, SCOPE_OK

ROOT = Path(__file__).resolve().parents[1]
SARA = {"Authorization": "Bearer sara-token"}
LOOP = [("list_files", {})]


# ---------------------------------------------------------------- version
def test_version_is_single_sourced():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "version" not in pyproject["project"] and "version" in pyproject["project"]["dynamic"]
    assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "kharness.__version__"}
    assert importlib.metadata.version("kharness") == __version__


# ---------------------------------------------------------------- grep
@pytest.fixture
def sandbox(deployment):
    (deployment / "files" / "finance" / "notes.md").write_text("a" * 5000 + "!\n\nsecond paragraph")
    c = Catalogue(deployment / "files", PermissionsManifest.from_file(deployment / "permissions.json"))
    c.ingest_all()
    return Sandbox(c, "sara", {"finance"})


def test_catastrophic_pattern_times_out_cleanly(sandbox):
    started = time.monotonic()
    with pytest.raises(SandboxError, match=r"longer than 0\.3s"):
        sandbox.grep("(a|aa)+$", seconds=0.3)
    assert time.monotonic() - started < 3


def test_pattern_length_is_capped(sandbox):
    with pytest.raises(SandboxError, match=f"longer than {MAX_PATTERN_CHARS}"):
        sandbox.grep("a" * (MAX_PATTERN_CHARS + 1))
    with pytest.raises(SandboxError, match="bad pattern"):
        sandbox.grep("(unclosed")


def test_ordinary_grep_still_finds_values(sandbox):
    hits = sandbox.grep("north")
    assert hits and hits[0]["value"] == "North" and hits[0]["pointer"]


def test_catastrophic_grep_from_the_model_is_a_tool_error(deployment, monkeypatch):
    monkeypatch.setattr("kharness.sandbox.GREP_SECONDS", 0.3)
    (deployment / "files" / "finance" / "notes.md").write_text("a" * 5000 + "!")
    h, _, _ = make_harness(deployment, [SCOPE_OK, [("grep", {"pattern": "(a|aa)+$"})], "No match."])
    started = time.monotonic()
    r = h.ask(h.settings.users["sara"], "Search", "c1")
    assert time.monotonic() - started < 5
    assert r.trace[0]["ok"] is False and "longer than" in json.loads(r.trace[0]["result"])["error"]


# ---------------------------------------------------------------- arithmetic bounds
def formula(expr, inputs=("x",), tests=None):
    return formula_from_draft(
        {
            "name": "f",
            "quantity": "q",
            "unit": "u",
            "inputs": [{"name": n, "unit": "u"} for n in inputs],
            "expression": expr,
            "tests": tests or [{"inputs": dict.fromkeys(inputs, 1), "expected": 1}],
        },
        "user.sara",
        "sara",
    )


@pytest.mark.parametrize("digits", ["-1000000000", "-1e15", "10**18", "19", "-19", "2.5"])
def test_round_digits_are_bounded(digits):
    reg = FormulaRegistry()
    f = formula(f"round(x, {digits})")
    started = time.monotonic()
    with pytest.raises(FormulaError, match="round"):
        reg.evaluate(f, {"x": 1.5})
    assert time.monotonic() - started < 1


def test_round_within_bounds_works():
    reg = FormulaRegistry()
    assert reg.evaluate(formula("round(x, 2)"), {"x": 1.23456}) == 1.23
    assert reg.evaluate(formula("round(x, -3)"), {"x": 123456}) == 123000
    assert reg.evaluate(formula("round(x)"), {"x": 2.6}) == 3
    assert reg.evaluate(formula("round(x, 18)"), {"x": 0.5}) == 0.5


def test_round_digits_from_an_input_are_bounded():
    reg = FormulaRegistry()
    f = formula("round(x, d)", inputs=("x", "d"), tests=[{"inputs": {"x": 1, "d": 0}, "expected": 1}])
    with pytest.raises(FormulaError, match="between -18 and 18"):
        reg.evaluate(f, {"x": 1.0, "d": -1e17})


@pytest.mark.parametrize(
    "expr",
    ["-" * 1500 + "x", "(" * 120 + "x" + ")" * 120, "x" + "+x" * 400, "abs(" * 120 + "x" + ")" * 120],
)
def test_deep_expression_is_a_clean_formula_error(expr):
    with pytest.raises(FormulaError, match=r"nests deeper|too complex|longer than"):
        formula(expr)


def test_deep_expression_approval_is_a_4xx_not_a_500(deployment):
    h, _, _ = make_harness(deployment, [])
    c = TestClient(create_app(h), raise_server_exceptions=False)
    deep = "x" + "+x" * 600
    from kharness.formulas import Formula, FormulaInput

    did = h.stage_formula("sara", Formula("deep", "user.sara", "q", "u", [FormulaInput("x", "u")], deep, [], "sara"))
    r = c.post(f"/api/formulas/drafts/{did}/approve", headers=SARA)
    assert r.status_code == 400 and "nests deeper" in r.json()["detail"]
    admin = c.post(
        "/api/admin/formulas",
        headers={"Authorization": "Bearer omar-token"},
        json={
            "name": "deep",
            "quantity": "deep_q",
            "unit": "u",
            "inputs": [{"name": "x", "unit": "u"}],
            "expression": "(" * 200 + "x" + ")" * 200,
            "tests": [{"inputs": {"x": 1}, "expected": 1}],
        },
    )
    assert admin.status_code == 400 and "nests deeper" in admin.json()["detail"]


# ---------------------------------------------------------------- seeds
def write_cfg(tmp_path, deployment, **extra):
    cfg = {
        "enterprise_name": "Enterprise",
        "scope": "finance",
        "data_dir": str(deployment),
        "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"}],
        "allowed_providers": ["local"],
        "models": [{"name": "l", "provider": "local", "model": "m"}],
        "roles": {"orchestrator": ["l"], "worker": ["l"]},
        "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}, *OWNER_USERS],
        **extra,
    }
    path = tmp_path / "h.json"
    path.write_text(json.dumps(cfg))
    return path


@pytest.mark.parametrize(
    ("content", "field"),
    [
        ('{"name": "k", "purpose": "p", "when_to_use": "w", "examples": []}', "steps"),
        ('{"name": "k", "purpose": "p", "when_to_use": "w", "steps": "one", "examples": []}', "steps"),
        ('{"name": "k", "purpose": "p", "when_to_use": "w", "steps": ["s"], "examples": [{"formula": "f"}]}', "inputs"),
        ("[1, 2]", "expected a JSON object"),
        ("{oops", "not valid JSON"),
    ],
)
def test_malformed_seed_kernel_names_file_and_field(tmp_path, deployment, content, field):
    (deployment / "kernels" / "enterprise" / "bad_seed.json").write_text(content)
    with pytest.raises(SeedError) as e:
        load_config(write_cfg(tmp_path, deployment))
    assert "bad_seed.json" in str(e.value) and field in str(e.value)


def test_seed_kernel_whose_example_fails_names_the_file(tmp_path, deployment):
    k = json.loads((deployment / "kernels" / "enterprise" / "margin.json").read_text())
    k["examples"][0]["expected"] = 0.99
    (deployment / "kernels" / "enterprise" / "margin.json").write_text(json.dumps(k))
    with pytest.raises(SeedError, match=r"margin\.json.*did not reproduce"):
        load_config(write_cfg(tmp_path, deployment))


def test_malformed_seed_formula_names_file_entry_and_field(tmp_path, deployment):
    bad = [dict(FORMULAS[0], tests="none")]
    (deployment / "formulas.json").write_text(json.dumps(bad))
    with pytest.raises(SeedError, match=r"formulas\.json: entry 1 \(net_margin\): field tests"):
        load_config(write_cfg(tmp_path, deployment))


# ---------------------------------------------------------------- strict config
@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("budgets", "max_rounds", True),
        ("budgets", "max_workers", False),
        ("budgets", "max_tokens", "5000"),
        ("budgets", "max_seconds", True),
        ("limits", "rate_limit_per_minute", True),
        ("limits", "max_history_turns", 2.0),
    ],
)
def test_booleans_and_strings_are_not_integers(section, key, value):
    cfg = json.loads(json.dumps(TEST_CFG))
    cfg[section] = {key: value}
    with pytest.raises(ConfigError, match=key):
        parse_config(cfg)


TEST_CFG = {
    "enterprise_name": "Enterprise",
    "scope": "finance",
    "data_dir": "data",
    "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"}],
    "allowed_providers": ["local"],
    "models": [{"name": "l", "provider": "local", "model": "m"}],
    "roles": {"orchestrator": ["l"], "worker": ["l"]},
    "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}, *OWNER_USERS],
}


def test_missing_permissions_manifest_fails_boot_unless_config_allows_it(tmp_path, deployment):
    (deployment / "permissions.json").unlink()
    with pytest.raises(ConfigError, match="allow_missing_permissions"):
        load_config(write_cfg(tmp_path, deployment))
    h = load_config(write_cfg(tmp_path, deployment, allow_missing_permissions=True))
    fid = h.catalogue.file_id_for("finance/sales.csv")
    assert h.catalogue.can_read(fid, "ops", set(), admin=True)
    assert not h.catalogue.can_read(fid, "someone", {"finance"})
    with pytest.raises(ConfigError, match="allow_missing_permissions"):
        parse_config(dict(TEST_CFG, allow_missing_permissions="yes"))


def test_config_budgets_reach_the_harness(tmp_path, deployment):
    h = load_config(write_cfg(tmp_path, deployment, budgets={"max_seconds": 7.5, "max_rounds": 3}))
    assert h.budgets.max_seconds == 7.5 and h.budgets.max_rounds == 3
    h = load_config(
        write_cfg(
            tmp_path,
            deployment,
            limits={
                "max_history_turns": 2,
                "max_conversations_per_user": 3,
                "conversation_ttl_seconds": 60,
                "max_saved_turns": 7,
            },
        )
    )
    store = h.conversations
    assert (store.max_turns, store.max_conversations, store.ttl_seconds, store.max_saved_turns) == (2, 3, 60, 7)


# ---------------------------------------------------------------- provider failures
class Failing:
    def __init__(self, exc, ready=True):
        self.exc = exc
        self.ready = ready
        self.calls = 0

    def available(self):
        return self.ready

    def complete(self, *a, **k):
        self.calls += 1
        raise self.exc


def test_every_provider_failure_and_fallback_is_logged_without_secrets(caplog, monkeypatch):
    monkeypatch.setenv("KH_SECRET_KEY", "sk-live-abcdef123456")

    class Cfg:
        api_key_env = "KH_SECRET_KEY"

    a = Failing(
        ProviderError("auth", "invalid key sk-live-abcdef123456 (Authorization: Bearer sk-live-abcdef123456)", 401)
    )
    a.config = Cfg()
    b = Failing(ProviderError("server", "upstream 502 " + "x" * 500, 502))
    router = ModelRouter(
        {"pa": a, "pb": b},
        [ModelProfile("ma", "pa", "model-a"), ModelProfile("mb", "pb", "model-b")],
        {"orchestrator": ["ma", "mb"]},
        {"pa", "pb"},
        max_retries=1,
        sleep=lambda s: None,
    )
    with caplog.at_level(logging.WARNING, logger="kharness.router"), pytest.raises(ProviderError) as e:
        router.complete("orchestrator", [], [], {"internal"})
    fails = [r for r in caplog.records if r.getMessage() == "provider call failed"]
    assert [(r.provider, r.model, r.kind, r.status, r.next) for r in fails] == [
        ("pa", "ma", "auth", 401, "fall back to mb"),
        ("pb", "mb", "server", 502, "retry"),
        ("pb", "mb", "server", 502, "give up"),
    ]
    assert all(len(r.reason) <= 200 for r in fails)
    text = caplog.text + json.dumps(e.value.failures)
    assert "sk-live-abcdef123456" not in text and "[redacted]" in text
    assert [f["model"] for f in e.value.failures] == ["ma", "mb", "mb"]
    assert any(r.getMessage() == "every approved model failed" for r in caplog.records)


def test_502_body_says_which_providers_failed_and_why(deployment):
    h, main, _ = make_harness(deployment, [])

    def fail(*a, **k):
        raise ProviderError("rate_limit", "slow down", 429)

    main.complete = fail
    c = TestClient(create_app(h), raise_server_exceptions=False)
    r = c.post("/api/ask", headers=SARA, json={"question": "q"})
    assert r.status_code == 502
    detail = r.json()["detail"]
    assert "every approved model failed" in detail["message"]
    assert {(f["model"], f["kind"], f["status"], f["reason"]) for f in detail["failures"]} == {
        ("cloud-main", "rate_limit", 429, "slow down"),
        ("local-main", "rate_limit", 429, "slow down"),
    }


# ---------------------------------------------------------------- conversation history
def test_turns_per_conversation_are_capped(tmp_path):
    s = ConversationStore(tmp_path, max_turns=2, max_conversations=5, ttl_seconds=100)
    for i in range(5):
        s.record("u", "c", f"q{i}", f"a{i}", set())
    assert [m.content for m in s.history("u", "c")] == ["q3", "a3", "q4", "a4"]


def test_conversations_per_user_are_lru_evicted(tmp_path):
    s = ConversationStore(tmp_path, max_turns=5, max_conversations=2, ttl_seconds=100)
    s.record("u", "c1", "q", "a", set())
    s.record("u", "c2", "q", "a", set())
    s.history("u", "c1")  # touching c1 makes c2 the least recently used
    s.record("u", "c3", "q", "a", set())
    assert [c["id"] for c in s.listing("u")] == ["c3", "c1"]
    s.record("v", "c1", "q", "a", set())  # other users have their own allowance
    assert len(s) == 3


def test_idle_conversations_expire(tmp_path):
    now = [0.0]
    s = ConversationStore(tmp_path, max_turns=5, max_conversations=5, ttl_seconds=10, clock=lambda: now[0])
    s.record("u", "c", "q", "a", set())
    now[0] = 5
    assert s.history("u", "c")
    now[0] = 16
    assert s.history("u", "c") == [] and len(s) == 0


def test_harness_sends_only_the_capped_history(deployment):
    h, main, _ = make_harness(
        deployment, [SCOPE_OK, "alpha", SCOPE_OK, "beta", SCOPE_OK, "gamma"], limits=Limits(max_history_turns=1)
    )
    u = h.settings.users["sara"]
    for q in ("Q1", "Q2", "Q3"):
        h.ask(u, q, "c")
    sent = [m.content for m in main.seen[-1]["messages"] if m.role in ("user", "assistant")]
    assert sent[:3] == ["Q2", "beta", "Q3"] and "Q1" not in sent and "alpha" not in sent


# ---------------------------------------------------------------- the per-turn time budget
def test_time_budget_forces_the_final_answer_without_tools(deployment):
    """Goes red if the max_seconds check is removed: the loop would keep offering tools."""
    script = [SCOPE_OK, LOOP, "Out of time.", LOOP, LOOP, LOOP, "late"]
    h, main, _ = make_harness(deployment, script, budgets=Budgets(max_seconds=5, max_tokens=10**9))
    s = Session(h, "sara", {"finance"})
    ticks = iter([0.0, 1.0] + [100.0] * 20)
    s.clock = lambda: next(ticks)
    r = s.ask("Loop")
    assert r.answer == "Out of time."
    assert len(main.seen) == 3
    assert main.seen[-1]["tools"] == [] and main.seen[-1]["messages"][-1].content == FINAL_NUDGE


def test_time_budget_stops_workers(deployment):
    """Goes red if the worker's max_seconds check is removed."""
    orch = [SCOPE_OK, [("spawn_workers", {"tasks": [{"task": "x", "file_ids": [FID]}]})], "Done."]
    h, _, w = make_harness(deployment, orch, [LOOP] * 5, budgets=Budgets(max_seconds=5, max_tokens=10**9))
    s = Session(h, "sara", {"finance"})
    ticks = iter([0.0, 1.0, 1.0] + [100.0] * 20)
    s.clock = lambda: next(ticks)
    r = s.ask("Spread out")
    result = json.loads(r.trace[-1]["result"])["results"][0]
    assert "budget" in result["missing"][0] and len(w.seen) == 1
