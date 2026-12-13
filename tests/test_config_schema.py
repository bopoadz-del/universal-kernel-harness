"""Strict config validation: every bad configuration fails loudly at boot, with a message naming the problem."""

import copy
import json
from pathlib import Path

import pytest

from kharness.config import ConfigError, default_state_dir, orchestrator_ready, parse_config, read_config
from kharness.harness import hash_token, load_config

from .conftest import OWNER_USERS

ROOT = Path(__file__).resolve().parents[1]
GOOD = {
    "enterprise_name": "Enterprise",
    "scope": "finance work",
    "data_dir": "data",
    "providers": [
        {"name": "cloud", "kind": "anthropic", "base_url": "https://api.anthropic.com", "api_key_env": "KH_T_KEY"},
        {"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"},
    ],
    "allowed_providers": ["cloud", "local"],
    "models": [{"name": "c", "provider": "cloud", "model": "m1"}, {"name": "l", "provider": "local", "model": "m2"}],
    "roles": {"orchestrator": ["c", "l"], "worker": ["l"]},
    "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}, *OWNER_USERS],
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
    assert default_state_dir("Head Office") == tmp_path / "xdg" / "kharness" / "head-office"


def test_orchestrator_ready_follows_keys(monkeypatch):
    cfg = parse_config(GOOD)
    monkeypatch.delenv("KH_T_KEY", raising=False)
    assert orchestrator_ready(cfg) == ["l"]
    monkeypatch.setenv("KH_T_KEY", "k")
    assert orchestrator_ready(cfg) == ["c", "l"]


@pytest.mark.parametrize("field", ["enterprise_name", "scope", "data_dir"])
@pytest.mark.parametrize("value", [" ", "   ", "\t\n", ""])
def test_blank_names_are_rejected(field, value):
    with pytest.raises(ConfigError, match=rf"{field}: .*(empty|at least 1)"):
        parse_config(dict(GOOD, **{field: value}))


@pytest.mark.parametrize(
    ("data_dir", "state_dir"),
    [
        ("data", "data"),
        ("data", "data/state"),
        ("data", "./data/runtime/"),
        ("data", "other/../data/state"),
        (".", "state"),
        ("/srv/kh/data", "/srv/kh/data/state"),
        ("/srv/kh/data/", "/srv/kh/data"),
    ],
)
def test_state_dir_inside_data_dir_is_rejected_by_the_schema(data_dir, state_dir):
    with pytest.raises(ConfigError, match=r"state_dir .* is inside data_dir"):
        parse_config(dict(GOOD, data_dir=data_dir, state_dir=state_dir))


@pytest.mark.parametrize(("data_dir", "state_dir"), [("data", "state"), ("data", "data-state"), ("data", "../state")])
def test_state_dir_beside_data_dir_is_accepted(data_dir, state_dir):
    assert parse_config(dict(GOOD, data_dir=data_dir, state_dir=state_dir)).state_dir == state_dir


def test_state_dir_inside_data_dir_is_rejected_at_load(tmp_path, deployment, monkeypatch):
    # absolute data_dir with a relative state_dir: only the resolved paths can tell; KHARNESS_STATE_DIR too
    monkeypatch.delenv("KHARNESS_STATE_DIR", raising=False)
    cfg = dict(GOOD, data_dir=str(deployment), state_dir=str(Path(deployment.name) / "state"))
    (deployment.parent / "h.json").write_text(json.dumps(cfg))
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        load_config(deployment.parent / "h.json")
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(deployment / "files"))
    (tmp_path / "h2.json").write_text(json.dumps(dict(GOOD, data_dir=str(deployment))))
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        load_config(tmp_path / "h2.json")
    # a symlink that leads into data_dir is caught too
    link = tmp_path / "sneaky"
    link.symlink_to(deployment / "kernels")
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(link))
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        load_config(tmp_path / "h2.json")
    assert not (deployment / "files" / "audit.jsonl").exists()


def test_harness_refuses_a_state_dir_inside_data_dir(deployment):
    from kharness.harness import Harness, Settings

    from .conftest import make_harness

    h0, _, _ = make_harness(deployment, [])
    for inside in (deployment, deployment / "state", deployment / "files" / "x"):
        with pytest.raises(ConfigError, match="inside the read-only data_dir"):
            Harness(Settings("Enterprise", "s", deployment, inside), h0.router)
    assert not (deployment / "state").exists() and not (deployment / "files" / "x").exists()


def test_a_full_session_never_writes_into_data_dir(deployment):
    """Boot, upload, approve a formula, answer, restart: the data_dir tree is byte-for-byte unchanged."""
    import hashlib

    from fastapi.testclient import TestClient

    from kharness.api import create_app

    from .conftest import make_harness
    from .test_end_to_end import SCOPE_OK

    def snapshot() -> dict[str, str]:
        return {
            str(p.relative_to(deployment)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(deployment.rglob("*"))
            if p.is_file()
        } | {str(p.relative_to(deployment)) + "/": "dir" for p in deployment.rglob("*") if p.is_dir()}

    before = snapshot()
    draft = {
        "name": "cost_ratio",
        "quantity": "cost_ratio",
        "unit": "ratio",
        "inputs": [{"name": "spend", "unit": "USD"}, {"name": "budget", "unit": "USD"}],
        "expression": "spend / budget",
        "tests": [{"inputs": {"spend": 50, "budget": 100}, "expected": 0.5}],
    }
    h, _, _ = make_harness(deployment, [SCOPE_OK, [("propose_formula", draft)], "Staged."])
    c = TestClient(create_app(h))
    auth = {"Authorization": "Bearer sara-token"}
    r = c.post("/api/files", headers=auth, files={"file": ("b.csv", b"a,b\n1,2\n", "text/csv")})
    assert r.status_code == 200, r.text
    assert c.post("/api/ask", headers=auth, json={"question": "Make a formula"}).status_code == 200
    (d,) = c.get("/api/formulas", headers=auth).json()["drafts"]
    assert c.post(f"/api/formulas/drafts/{d['draft_id']}/approve", headers=auth).status_code == 200
    h.save_state()
    h2, _, _ = make_harness(deployment, [])  # restart on the same dirs
    assert h2.registry.get("user.sara.cost_ratio").expression == "spend / budget"
    assert (deployment.parent / "state" / "uploads" / "sara" / "b.csv").exists()
    assert snapshot() == before


def test_guard_resolves_symlinks_itself(tmp_path, deployment):
    """ensure_outside resolves both paths: a state_dir symlink outside data_dir that points into it is refused,
    and so is a data_dir reached through a symlink, whoever calls the guard (not only resolve_dirs)."""
    from kharness.config import ensure_outside
    from kharness.harness import Harness, Settings

    from .conftest import make_harness

    link = tmp_path / "state-link"
    link.symlink_to(deployment / "files")
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        ensure_outside(link, deployment)
    data_link = tmp_path / "data-link"
    data_link.symlink_to(deployment)
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        ensure_outside(deployment / "state", data_link)
    ensure_outside(tmp_path / "elsewhere", deployment)  # a real directory outside is fine
    h0, _, _ = make_harness(deployment, [])
    with pytest.raises(ConfigError, match="inside the read-only data_dir"):
        Harness(Settings("Enterprise", "s", deployment, link), h0.router)
    assert not (deployment / "files" / "audit.jsonl").exists()
