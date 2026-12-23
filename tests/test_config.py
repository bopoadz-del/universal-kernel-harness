"""Loading a deployment config: token hashes from env, provider readiness, the smoke command."""

import json

import pytest

from kharness import cli
from kharness.adapters.base import ProviderConfig
from kharness.config import BudgetSpec, LimitsSpec, ScheduleSpec
from kharness.harness import hash_token, load_config

from .conftest import OWNER_USERS, make_harness
from .test_config_schema import GOOD
from .test_end_to_end import SCOPE_OK, margin_script


def write_config(tmp_path, data_dir, user):
    cfg = {
        "enterprise_name": "Enterprise",
        "scope": "finance work",
        "data_dir": str(data_dir),
        "providers": [
            {
                "name": "cloud",
                "kind": "anthropic",
                "base_url": "https://api.anthropic.com",
                "api_key_env": "KH_TEST_CLOUD_KEY",
            },
            {"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"},
        ],
        "allowed_providers": ["cloud", "local"],
        "models": [
            {"name": "c", "provider": "cloud", "model": "m1"},
            {"name": "l", "provider": "local", "model": "m2"},
        ],
        "roles": {"orchestrator": ["c", "l"], "worker": ["l"]},
        "users": [user, *OWNER_USERS],
    }
    p = tmp_path / "harness.json"
    p.write_text(json.dumps(cfg))
    return p


def test_token_hash_from_env_and_provider_readiness(tmp_path, deployment, monkeypatch):
    p = write_config(tmp_path, deployment, {"id": "ops", "admin": True, "token_sha256_env": "KH_TEST_TOKEN_HASH"})
    monkeypatch.delenv("KH_TEST_TOKEN_HASH", raising=False)
    with pytest.raises(ValueError, match="KH_TEST_TOKEN_HASH"):
        load_config(p)
    monkeypatch.setenv("KH_TEST_TOKEN_HASH", hash_token("t0k"))
    monkeypatch.delenv("KH_TEST_CLOUD_KEY", raising=False)
    h = load_config(p)
    assert h.authenticate("t0k").id == "ops"
    assert h.versions()["providers_ready"] == {"cloud": False, "local": True}
    assert [m.name for m in h.router.candidates("orchestrator", {"internal"})] == ["l"]
    monkeypatch.setenv("KH_TEST_CLOUD_KEY", "x")
    assert [m.name for m in h.router.candidates("orchestrator", {"internal"})] == ["c", "l"]


def test_bad_token_hash_rejected(tmp_path, deployment):
    p = write_config(tmp_path, deployment, {"id": "ops", "token_sha256": "paste the hash here"})
    with pytest.raises(ValueError, match="sha256"):
        load_config(p)


def test_provider_config_available():
    assert ProviderConfig("l", "openai_compat", "http://x").available()
    assert not ProviderConfig("c", "anthropic", "http://x", api_key_env="KH_TEST_UNSET_VAR").available()


def test_smoke_passes_on_verified_answer_and_fails_on_invented_figure(deployment, monkeypatch, capsys):
    h, _, _ = make_harness(deployment, margin_script())
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    assert cli.smoke("unused.json", "sara", "What was North's net margin in October?", False) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "providers ready" in out

    h2, _, _ = make_harness(deployment, [SCOPE_OK, "North net margin was 31%."])
    monkeypatch.setattr(cli, "load_config", lambda path: h2)
    assert cli.smoke("unused.json", "sara", "What was North's net margin in October?", False) == 1
    assert "failed verification" in capsys.readouterr().out


def test_ui_ships_inside_the_installed_package():
    from importlib.resources import files

    assert (files("kharness") / "ui" / "index.html").is_file()


def test_every_limit_budget_and_schedule_rule_reaches_the_running_harness(tmp_path, deployment):
    """Each is given a value of its own, so none can be left behind or land in another's place."""
    path, given = tmp_path / "h.json", {}
    for part, spec in (("limits", LimitsSpec), ("budgets", BudgetSpec), ("schedule", ScheduleSpec)):
        given[part] = {k: type(f.default)(f.default + n) for n, (k, f) in enumerate(spec.model_fields.items(), 1)}
    given["budgets"]["correction_rounds"] = 2
    path.write_text(json.dumps(GOOD | {"data_dir": str(deployment)} | given))
    h = load_config(path)
    assert {k: getattr(h.limits, k) for k in given["limits"]} == given["limits"]
    assert {k: getattr(h.budgets, k) for k in given["budgets"]} == given["budgets"]
    assert {k: getattr(h.scheduler.rules, k) for k in given["schedule"]} == given["schedule"]
    lim, gate = given["limits"], h.egress.limits
    assert (gate.max_open, gate.approval_seconds, gate.keep_seconds) == (
        lim["max_open_actions"],
        lim["approval_ttl_seconds"],
        lim["actions_kept_seconds"],
    )
    assert (h.memory.max_items, h.memory.max_chars) == (lim["memory_max_items"], lim["memory_max_chars"])
    assert (h.inbox.keep, h.egress.store.keep_seconds) == (lim["messages_kept"], lim["actions_kept_seconds"])
