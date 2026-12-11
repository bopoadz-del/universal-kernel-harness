"""Strict config validation: every bad configuration fails loudly at boot, with a message naming the problem."""

import copy
import json
from pathlib import Path

import pytest

from kharness.config import ConfigError, default_state_dir, orchestrator_ready, parse_config, read_config
from kharness.harness import hash_token, load_config

ROOT = Path(__file__).resolve().parents[1]
GOOD = {
    "enterprise_name": "Acme",
    "scope": "finance work",
    "data_dir": "data",
    "providers": [
        {"name": "cloud", "kind": "anthropic", "base_url": "https://api.anthropic.com", "api_key_env": "KH_T_KEY"},
        {"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"},
    ],
    "allowed_providers": ["cloud", "local"],
    "models": [{"name": "c", "provider": "cloud", "model": "m1"}, {"name": "l", "provider": "local", "model": "m2"}],
    "roles": {"orchestrator": ["c", "l"], "worker": ["l"]},
    "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}],
}


def bad(mutate):
    cfg = copy.deepcopy(GOOD)
    mutate(cfg)
    return cfg


BAD = {
    "unknown top-level key": (lambda c: c.update(extra_setting=1), "extra_setting"),
    "unknown provider key": (lambda c: c["providers"][0].update(api_key="sk-..."), "api_key"),
    "role names unknown model": (lambda c: c["roles"].update(worker=["ghost"]), "unknown models"),
    "model names unknown provider": (lambda c: c["models"][0].update(provider="nowhere"), "unknown provider"),
    "allowlist names unknown provider": (lambda c: c["allowed_providers"].append("mystery"), "unknown provider"),
    "empty role": (lambda c: c["roles"].update(orchestrator=[]), "at least one model"),
    "missing worker role": (lambda c: c["roles"].pop("worker"), "worker"),
    "unknown role": (lambda c: c["roles"].update(reviewer=["c"]), "unknown role"),
    "negative budget": (lambda c: c.update(budgets={"max_rounds": 0}), "max_rounds"),
    "unknown budget key": (lambda c: c.update(budgets={"max_round": 5}), "max_round"),
    "budget of wrong type": (lambda c: c.update(budgets={"max_tokens": "lots"}), "max_tokens"),
    "duplicate model name": (
        lambda c: c["models"].append({"name": "c", "provider": "local", "model": "x"}),
        "duplicate",
    ),
    "duplicate provider": (lambda c: c["providers"].append(dict(c["providers"][1])), "duplicate provider"),
    "duplicate user": (lambda c: c["users"].append(dict(c["users"][0])), "duplicate user"),
    "missing data_dir": (lambda c: c.pop("data_dir"), "data_dir"),
    "unknown data class": (lambda c: c["models"][0].update(data_classes=["secret"]), "unknown data classes"),
    "unknown provider kind": (lambda c: c["providers"][0].update(kind="bedrock"), "kind"),
    "bad base url": (lambda c: c["providers"][0].update(base_url="api.anthropic.com"), "base_url"),
    "no allowed provider serves a role": (
        lambda c: c.update(allowed_providers=["cloud"]) or c["roles"].update(worker=["l"]),
        "worker",
    ),
    "malformed token hash": (lambda c: c["users"][0].update(token_sha256="paste the hash here"), "sha256"),
    "both token sources": (lambda c: c["users"][0].update(token_sha256_env="X"), "exactly one"),
    "no admin": (lambda c: c["users"][0].update(admin=False), "admin"),
    "empty providers": (lambda c: c.update(providers=[]), "providers"),
    "limits out of range": (lambda c: c.update(limits={"max_question_chars": 0}), "max_question_chars"),
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_bad_config_fails_loudly(case):
    mutate, needle = BAD[case]
    with pytest.raises(ConfigError) as exc:
        parse_config(bad(mutate))
    assert needle in str(exc.value), str(exc.value)


def test_good_config_and_shipped_configs_validate(monkeypatch):
    parse_config(GOOD)
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", hash_token("t"))
    for p in (ROOT / "deploy" / "harness.json", ROOT / "example" / "harness.json"):
        read_config(p)


def test_missing_or_unparseable_file(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        read_config(tmp_path / "nope.json")
    (tmp_path / "x.json").write_text("{not json")
    with pytest.raises(ConfigError, match="not valid JSON"):
        read_config(tmp_path / "x.json")


def test_data_dir_must_exist(tmp_path):
    (tmp_path / "h.json").write_text(json.dumps(GOOD))
    with pytest.raises(ConfigError, match="data_dir"):
        load_config(tmp_path / "h.json")


def test_unknown_data_class_in_permissions_manifest_stops_boot(tmp_path, deployment):
    (deployment / "permissions.json").write_text(
        json.dumps({"finance/*": {"owner": "cfo", "readers": ["*"], "data_class": "top-secret"}})
    )
    cfg = dict(GOOD, data_dir=str(deployment))
    (tmp_path / "h.json").write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="unknown data class 'top-secret'"):
        load_config(tmp_path / "h.json")


def test_state_dir_resolution(tmp_path, deployment, monkeypatch):
    cfg = dict(GOOD, data_dir=str(deployment), state_dir="runtime")
    (tmp_path / "h.json").write_text(json.dumps(cfg))
    monkeypatch.delenv("KHARNESS_STATE_DIR", raising=False)
    h = load_config(tmp_path / "h.json")
    assert h.state_dir == (tmp_path / "runtime").resolve()
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(tmp_path / "env-state"))
    assert load_config(tmp_path / "h.json").state_dir == (tmp_path / "env-state").resolve()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert default_state_dir("Example Co") == tmp_path / "xdg" / "kharness" / "example-co"


def test_orchestrator_ready_follows_keys(monkeypatch):
    cfg = parse_config(GOOD)
    monkeypatch.delenv("KH_T_KEY", raising=False)
    assert orchestrator_ready(cfg) == ["l"]
    monkeypatch.setenv("KH_T_KEY", "k")
    assert orchestrator_ready(cfg) == ["c", "l"]
