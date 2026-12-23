"""Every CLI subcommand, through the real entry point."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from kharness import cli
from kharness.harness import hash_token

from .conftest import OWNER_USERS, make_harness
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
    assert e.value.code == 0 and "OK: Enterprise" in capsys.readouterr().out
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
        "enterprise_name": "Enterprise",
        "scope": "finance",
        "data_dir": str(deployment),
        "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"}],
        "allowed_providers": ["local"],
        "models": [{"name": "l", "provider": "local", "model": "m"}],
        "roles": {"orchestrator": ["l"], "worker": ["l"]},
        "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}, *OWNER_USERS],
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
        cli.main(["smoke", "--user", "sara", "--question", "What was North's net margin in October?"])
    assert e.value.code == 0 and "PASS" in capsys.readouterr().out
    with pytest.raises(SystemExit) as e:
        cli.main(["smoke", "--user", "nobody", "--question", "q"])
    assert e.value.code == 2


def write_questions(tmp_path, questions):
    p = tmp_path / "questions.json"
    p.write_text(json.dumps({"questions": questions}))
    return p


def test_eval_scores_a_question_set(tmp_path, deployment, monkeypatch, capsys):
    script = [*margin_script(), SCOPE_OK, "North net margin was 31%.", '{"in_scope": false, "reason": "food"}']
    h, _main, _ = make_harness(deployment, script)
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    qs = write_questions(
        tmp_path,
        [
            {
                "id": "good",
                "question": "North net margin?",
                "expect": {"figures": ["25%", "1.2 million"], "contains": ["North"]},
            },
            {"id": "invented", "question": "North net margin again?", "expect": {"figures": ["25%"]}},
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
    assert "answer: 'North net margin was [figure removed].'" in out  # what a failed question got, in the log
    records = [r["record"]["cost"] for r in h.audit.tail(100) if r["kind"] == "answer"]
    assert len(records) == 3 and data["spent"]["tokens_in"] == sum(c["tokens_in"] for c in records) > 0
    assert f"spent: {data['spent']['tokens_in']} tokens in" in out


@pytest.mark.parametrize("cmd", ["eval", "smoke"])
def test_each_question_is_asked_on_its_own_and_no_chat_is_kept(tmp_path, deployment, monkeypatch, capsys, cmd):
    note = ("save_note", {"scope": "chat", "type": "user_correction", "content": {"correction": "Be brief"}})
    h, main, _ = make_harness(deployment, [SCOPE_OK, "A real chat.", *[SCOPE_OK, [note], "The first answer."] * 2])
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    h.ask(h.settings.users["sara"], "Mine", "real")
    qs = write_questions(tmp_path, [{"id": "same", "question": "Asked twice"}])
    args = {"eval": ["--questions", str(qs)], "smoke": ["--question", "Asked twice", "--allow-no-sources"]}[cmd]
    code = {"eval": 1, "smoke": 0}[cmd]  # an eval counts an answer without a source as wrong
    for _ in range(2):
        with pytest.raises(SystemExit) as e:
            cli.main([cmd, "--user", "sara", *args])
        assert e.value.code == code
        said = [m.content for m in main.seen[-1]["messages"] if m.role in ("user", "assistant") and m.content]
        assert said == ["Asked twice"]
    assert [x["id"] for x in h.conversations.listing("sara")] == ["real"]
    assert h.notebook.end_other_chats([]) == 0  # no chat notebook was left behind


def test_eval_fails_below_pass_mark_and_restricts_to_one_model(tmp_path, deployment, monkeypatch, capsys):
    h, main, _ = make_harness(deployment, [SCOPE_OK, "I cannot find that."])
    monkeypatch.setattr(cli, "load_config", lambda path: h)
    qs = write_questions(tmp_path, [{"question": "North revenue?", "expect": {"figures": ["1,200,000"]}}])
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--questions", str(qs), "--model", "local-main"])
    out = capsys.readouterr().out
    assert e.value.code == 1 and "missing figure 1,200,000" in out and "for model local-main" in out
    assert main.seen[-1]["model"] == "open-model"
    with pytest.raises(SystemExit) as e:
        cli.main(["eval", "--questions", str(qs), "--model", "ghost"])
    assert e.value.code == 2 and "no model profile named 'ghost'" in capsys.readouterr().err


def test_question_set_format_is_validated(tmp_path):
    with pytest.raises(ValueError, match="questions"):
        cli.load_question_set(write_questions(tmp_path, []))
    with pytest.raises(ValueError, match="expect"):
        cli.load_question_set(write_questions(tmp_path, [{"question": "q", "expect": {"answer": "x"}}]))
    shipped = cli.load_question_set(ROOT / "example" / "questions.json")
    assert len(shipped) >= 15 and shipped[-1]["expect"]["declined"] is True
    ids = [q["id"] for q in shipped]
    for kind in ("line-amount-", "bill-total-", "bill-collection-total-", "share-bill-"):  # each kernel and formula
        assert [i for i in ids if i.startswith(kind)], kind
    assert sum(i.startswith(("summary-", "general-summary-")) for i in ids) >= 3
    assert all(q["expect"].get("figures") for q in shipped[:-1])  # every in-scope question expects a figure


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
    for cmd in ("serve", "token", "check-config", "smoke", "eval", "verify-audit", "migrate-state"):
        assert cmd in r.stdout


GOOD_CFG = {
    "enterprise_name": "Enterprise",
    "scope": "finance",
    "providers": [{"name": "local", "kind": "openai_compat", "base_url": "http://localhost:11434/v1"}],
    "allowed_providers": ["local"],
    "models": [{"name": "l", "provider": "local", "model": "m"}],
    "roles": {"orchestrator": ["l"], "worker": ["l"]},
    "users": [{"id": "ops", "admin": True, "token_sha256": hash_token("t")}, *OWNER_USERS],
}


def run_cli(*args):
    """Run the real entry point in a child process: what an operator sees on the terminal."""
    return subprocess.run([sys.executable, "-m", "kharness", *args], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("cmd", [["smoke", "--question", "q"], ["verify-audit"], ["eval", "--questions", "q.json"]])
@pytest.mark.parametrize(
    "config",
    [
        "missing",  # no such file
        "{not json",
        '{"enterprise_name": "Enterprise"}',  # breaks the schema
    ],
)
def test_bad_config_is_one_clean_line_not_a_traceback(tmp_path, cmd, config):
    path = tmp_path / "h.json"
    if config != "missing":
        path.write_text(config)
    (tmp_path / "q.json").write_text('{"questions": [{"question": "q"}]}')
    r = subprocess.run(
        [sys.executable, "-m", "kharness", *cmd, "--config", str(path)],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert r.returncode == 2, r.stderr
    assert "Traceback" not in r.stderr and r.stderr.startswith(f"kharness {cmd[0]}: error:")
    assert len(r.stderr.strip().splitlines()) == 1


@pytest.mark.parametrize(
    ("questions", "message"),
    [
        (None, "does not exist"),
        ("{oops", "not valid JSON"),
        ('{"questions": [{"question": "q", "expect": {"figures": 5}}]}', "expect.figures must be a list"),
        ('{"questions": [{"question": "q", "expect": {"declined": "yes"}}]}', "expect.declined must be true or false"),
        ('{"questions": [{"question": "q", "id": "a"}, {"question": "r", "id": "a"}]}', "unique"),
        ('{"questions": [{"question": "q", "extra": 1}]}', "unknown keys"),
        ("[1, 2]", "expected"),
    ],
)
def test_bad_question_set_is_one_clean_line(tmp_path, deployment, questions, message):
    cfg = dict(GOOD_CFG, data_dir=str(deployment))
    (tmp_path / "h.json").write_text(json.dumps(cfg))
    qs = tmp_path / "qs.json"
    if questions is not None:
        qs.write_text(questions)
    r = run_cli("eval", "--config", str(tmp_path / "h.json"), "--questions", str(qs))
    assert r.returncode == 2 and "Traceback" not in r.stderr
    assert message in r.stderr and r.stderr.startswith("kharness eval: error:")
    assert len(r.stderr.strip().splitlines()) == 1


def test_bad_seed_kernel_through_the_cli_names_the_file(tmp_path, deployment):
    (deployment / "kernels" / "enterprise" / "broken.json").write_text('{"name": "x", "purpose": "p"}')
    cfg = dict(GOOD_CFG, data_dir=str(deployment))
    (tmp_path / "h.json").write_text(json.dumps(cfg))
    r = run_cli("smoke", "--config", str(tmp_path / "h.json"), "--question", "q")
    assert r.returncode == 2 and "Traceback" not in r.stderr
    assert "broken.json" in r.stderr and "when_to_use" in r.stderr


def test_verify_audit_reports_a_truncated_log_without_writing(tmp_path, deployment, monkeypatch, capsys):
    cfg = dict(GOOD_CFG, data_dir=str(deployment), state_dir=str(tmp_path / "st"))
    monkeypatch.delenv("KHARNESS_STATE_DIR", raising=False)
    (tmp_path / "h.json").write_text(json.dumps(cfg))
    from kharness.audit import AuditLog

    log = AuditLog(tmp_path / "st" / "audit.jsonl")
    for i in range(3):
        log.append("answer", {"i": i})
    lines = log.path.read_text().splitlines()
    log.path.write_text(lines[0] + "\n")
    before = (log.path.read_bytes(), log.anchor_path.read_bytes())
    with pytest.raises(SystemExit) as e:
        cli.main(["verify-audit", "--config", str(tmp_path / "h.json")])
    assert e.value.code == 1 and "BROKEN" in capsys.readouterr().out
    assert (log.path.read_bytes(), log.anchor_path.read_bytes()) == before
