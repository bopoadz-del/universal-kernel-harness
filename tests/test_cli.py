"""Every CLI subcommand, through the real entry point."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kharness import cli
from kharness.harness import hash_token

from .conftest import make_harness
from .test_end_to_end import SCOPE_OK, margin_script

ROOT = Path(__file__).resolve().parents[1]


def test_token(capsys):
    cli.main(["token"])
    out = capsys.readouterr().out.splitlines()
    token = out[0].split()[-1]
    assert out[1].split()[-1] == hash_token(token)


def test_check_config(monkeypatch, capsys):
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", hash_token("t"))
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(ROOT / "example" / "harness.json")])
    assert e.value.code == 0 and "OK: Example Co" in capsys.readouterr().out
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(ROOT / "deploy" / "harness.json"), "--require-provider"])
    assert e.value.code == 3
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(ROOT / "deploy" / "harness.json"), "--require-provider"])
    assert e.value.code == 0
    monkeypatch.setenv("KHARNESS_ADMIN_TOKEN_SHA256", "not-a-hash")
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(ROOT / "deploy" / "harness.json")])
    assert e.value.code == 2 and "sha256" in capsys.readouterr().out


def test_verify_audit(tmp_path, deployment, monkeypatch, capsys):
    cfg = {
        "enterprise_name": "Acme",
        "scope": "finance",
        "data_dir": str(deployment),
        "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"}],
        "allowed_providers": ["local"],
        "models": [{"name": "l", "provider": "local", "model": "m"}],
        "roles": {"orchestrator": ["l"], "worker": ["l"]},
        "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}],
    }
    p = tmp_path / "h.json"
    p.write_text(json.dumps(cfg))
    from kharness.harness import load_config

    h = load_config(p)
    h.audit.append("answer", {"user": "ops", "answer": "a"})
    with pytest.raises(SystemExit) as e:
        cli.main(["verify-audit", "--config", str(p)])
    assert e.value.code == 0 and capsys.readouterr().out.startswith("OK: 1 entries")
    h.audit.path.write_text(h.audit.path.read_text().replace('"a"', '"b"'))
    with pytest.raises(SystemExit) as e:
        cli.main(["verify-audit", "--config", str(p)])
    assert e.value.code == 1 and "BROKEN" in capsys.readouterr().out


def test_smoke_through_main(deployment, monkeypatch, capsys):
    h, _, _ = make_harness(deployment, margin_script())
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    with pytest.raises(SystemExit) as e:
        cli.main(["smoke", "--user", "sara", "--question", "What was Riyadh's net margin in October?"])
    assert e.value.code == 0 and "PASS" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.main(["smoke", "--user", "nobody", "--question", "q"])
    assert e.value.code == 2


def write_questions(tmp_path, questions):
    p = tmp_path / "questions.json"
    p.write_text(json.dumps({"questions": questions}))
    return p


def test_eval_scores_a_question_set(tmp_path, deployment, monkeypatch, capsys):
    script = [*margin_script(), SCOPE_OK, "Riyadh net margin was 31%.", '{"in_scope": false, "reason": "food"}']
    h, _main, _ = make_harness(deployment, script)
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    qs = write_questions(
        tmp_path,
        [
            {
                "id": "good",
                "question": "Riyadh net margin?",
                "expect": {"figures": ["25%", "1.2 million"], "contains": ["Riyadh"]},
            },
            {"id": "invented", "question": "Riyadh net margin again?", "expect": {"figures": ["25%"]}},
            {"id": "recipe", "question": "Lasagne?", "expect": {"declined": True}},
        ],
    )
    report = tmp_path / "report.json"
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--questions", str(qs), "--user", "sara", "--min-score", "0.6", "--report", str(report)])
    out = capsys.readouterr().out
    assert e.value.code == 0 and "SCORE 2/3" in out and "FAIL invented" in out and "figure(s) failed" in out
    data = json.loads(report.read_text())
    assert [r["passed"] for r in data["results"]] == [True, False, True]


def test_eval_fails_below_pass_mark_and_restricts_to_one_model(tmp_path, deployment, monkeypatch, capsys):
    h, main, _ = make_harness(deployment, [SCOPE_OK, "I cannot find that."])
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    qs = write_questions(tmp_path, [{"question": "Riyadh revenue?", "expect": {"figures": ["1,200,000"]}}])
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--questions", str(qs), "--model", "local-main"])
    out = capsys.readouterr().out
    assert e.value.code == 1 and "missing figure 1,200,000" in out and "for model local-main" in out
    assert main.seen[-1]["model"] == "open-model"
    with pytest.raises(ValueError, match="no model profile"):
        cli.main(["eval", "--questions", str(qs), "--model", "ghost"])


def test_question_set_format_is_validated(tmp_path):
    with pytest.raises(ValueError, match="questions"):
        cli.load_question_set(write_questions(tmp_path, []))
    with pytest.raises(ValueError, match="expect"):
        cli.load_question_set(write_questions(tmp_path, [{"question": "q", "expect": {"answer": "x"}}]))
    shipped = cli.load_question_set(ROOT / "example" / "questions.json")
    assert len(shipped) == 4 and shipped[3]["expect"]["declined"] is True


def test_serve_boots_the_app(monkeypatch, deployment):
    h, _, _ = make_harness(deployment, [])
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    seen = {}

    def fake_run(app, host, port, log_config):
        seen.update(app=app, host=host, port=port)

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    cli.main(["serve", "--config", "x.json", "--host", "0.0.0.0", "--port", "9000", "--log-level", "WARNING"])
    assert seen["port"] == 9000 and seen["host"] == "0.0.0.0"
    from fastapi.testclient import TestClient

    assert TestClient(seen["app"]).get("/api/health").json()["ok"] is True


def test_console_entry_point_runs():
    r = subprocess.run([sys.executable, "-m", "kharness", "--help"], capture_output=True, text=True, check=False)
    assert r.returncode == 0
    for cmd in ("serve", "token", "check-config", "smoke", "eval", "verify-audit"):
        assert cmd in r.stdout
