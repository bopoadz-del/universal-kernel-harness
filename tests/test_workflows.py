"""What the GitHub workflows do: parsed from the YAML, and their shell steps run here against stub tools.

Each property below is one the pipeline relies on; removing it from a workflow fails a test here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = {p.name: p for p in sorted(WF_DIR.glob("*.yml"))}
SHA_PIN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")


def load(name: str) -> dict[str, Any]:
    doc = yaml.safe_load(WORKFLOWS[name].read_text(encoding="utf-8"))
    if True in doc:  # YAML 1.1 reads the key `on` as true
        doc["on"] = doc.pop(True)
    return doc


def jobs(name: str) -> dict[str, dict[str, Any]]:
    return load(name)["jobs"]


def called(job: dict[str, Any]) -> str | None:
    """The workflow file a job calls (uses: ./.github/workflows/X.yml), if it is a reusable-workflow call."""
    uses = job.get("uses")
    if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
        return uses.rsplit("/", 1)[1]
    return None


def needs(job: dict[str, Any]) -> list[str]:
    n = job.get("needs", [])
    return [n] if isinstance(n, str) else list(n)


def upstream(name: str, job_id: str) -> set[str]:
    """Every job that must succeed before `job_id` starts, reusable-workflow calls expanded into their jobs."""
    all_jobs = jobs(name)
    seen: set[str] = set()
    todo = needs(all_jobs[job_id])
    while todo:
        j = todo.pop()
        if j in seen:
            continue
        seen.add(j)
        target = called(all_jobs[j])
        if target:
            seen |= set(jobs(target))
        todo += needs(all_jobs[j])
    return seen


def steps(name: str, job_id: str) -> list[dict[str, Any]]:
    return jobs(name)[job_id].get("steps", [])


def step_with(name: str, job_id: str, needle: str) -> dict[str, Any]:
    found = [s for s in steps(name, job_id) if needle in str(s.get("run", "")) or needle == s.get("name")]
    assert found, f"{name}:{job_id} has no step with {needle!r}"
    return found[0]


def deploy_jobs() -> list[tuple[str, str]]:
    out = []
    for wf in WORKFLOWS:
        for jid, job in jobs(wf).items():
            if any("./scripts/deploy_aws.sh" in str(s.get("run", "")) for s in job.get("steps", [])):
                out.append((wf, jid))
    return out


def run_step(script: str, env: dict[str, str], cwd: Path, path_dirs: list[Path] = ()) -> subprocess.CompletedProcess:
    """Run a step's shell the way the runner does (bash -e -o pipefail), with stub tools first on PATH."""
    path = ":".join([*map(str, path_dirs), "/usr/bin", "/bin"])
    full = {"PATH": path, "HOME": str(cwd), **env}
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env=full,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(exist_ok=True)
    p = bin_dir / name
    p.write_text("#!/bin/bash\n" + body)
    p.chmod(0o755)


# ---------------------------------------------------------------- structure


def test_expected_workflows_exist() -> None:
    assert {"ci.yml", "deploy-aws.yml", "checks.yml"} <= set(WORKFLOWS)
    assert "workflow_call" in load("checks.yml")["on"]
    assert {"lint", "test", "image"} <= set(jobs("checks.yml"))


@pytest.mark.parametrize("wf", sorted(WORKFLOWS))
def test_every_job_has_a_timeout(wf: str) -> None:
    for jid, job in jobs(wf).items():
        if called(job):
            continue  # a reusable-workflow call takes no timeout; the called jobs carry their own (checked here too)
        t = job.get("timeout-minutes")
        assert isinstance(t, int) and 0 < t <= 60, (wf, jid, t)


def test_deploy_jobs_need_lint_test_and_image() -> None:
    found = deploy_jobs()
    assert {wf for wf, _ in found} == {"ci.yml", "deploy-aws.yml"}, found
    for wf, jid in found:
        assert {"lint", "test", "image"} <= upstream(wf, jid), (wf, jid, upstream(wf, jid))
    assert {"gate"} <= upstream("ci.yml", "deploy")


def test_ci_deploy_waits_for_every_other_job_in_its_run() -> None:
    """The deploy is the last step of ci: every other job of the workflow, the live smoke included, gates it."""
    all_jobs = set(jobs("ci.yml"))
    for wf, jid in deploy_jobs():
        if wf == "ci.yml":
            assert all_jobs - {jid} <= upstream(wf, jid), sorted(all_jobs - {jid} - upstream(wf, jid))


def _https_choices() -> set[str]:
    """The settings deploy_aws.sh names when it refuses to deploy without a certificate."""
    script = (ROOT / "scripts" / "deploy_aws.sh").read_text()
    line = next(ln for ln in script.splitlines() if "die" in ln and "clear text" in ln)
    return set(re.findall(r"KHARNESS_[A-Z_]+", line))


def test_deploy_jobs_pass_every_https_choice_the_script_offers() -> None:
    names = _https_choices()
    assert len(names) >= 3, names
    for wf, jid in deploy_jobs():
        for step in jobs(wf)[jid].get("steps", []):
            if "./scripts/deploy_aws.sh" in str(step.get("run", "")):
                assert names <= set(step.get("env", {})), (wf, jid, sorted(names - set(step.get("env", {}))))


def test_ci_deploys_only_on_push_to_main_with_secrets() -> None:
    cond = jobs("ci.yml")["deploy"]["if"]
    for part in (
        "github.event_name == 'push'",
        "github.ref == 'refs/heads/main'",
        "needs.gate.outputs.have_aws == 'true'",
    ):
        assert part in cond, part
    assert "needs.gate.outputs.have_provider_keys == 'true'" in jobs("ci.yml")["live-smoke"]["if"]


@pytest.mark.parametrize("wf", sorted(WORKFLOWS))
def test_permissions_are_least_privilege(wf: str) -> None:
    doc = load(wf)
    assert doc.get("permissions") == {}, f"{wf}: top-level permissions must be empty"
    for jid, job in doc["jobs"].items():
        perms = job.get("permissions", {})
        assert isinstance(perms, dict), (wf, jid, perms)
        assert set(perms.values()) <= {"read", "none"}, (wf, jid, perms)  # no write scope anywhere
        # a deploy job also reads its own run (actions) and the image job's annotation (checks) through the
        # GitHub API, which is how deploy_aws.sh confirms the CI run; no other job reads either
        allowed = {"contents", "actions", "checks"} if jid == "deploy" else {"contents"}
        assert set(perms) <= allowed, (wf, jid, perms)


def test_deploy_jobs_give_the_script_a_read_only_token_to_confirm_the_ci_run() -> None:
    for wf in ("ci.yml", "deploy-aws.yml"):
        job = jobs(wf)["deploy"]
        assert job["permissions"] == {"contents": "read", "actions": "read", "checks": "read"}, wf
        env = next(s for s in job["steps"] if s.get("id") == "deploy")["env"]
        assert env["GITHUB_TOKEN"] == "${{ github.token }}", wf
    # the image job annotates the image id it verified; deploy_aws.sh reads exactly that annotation back
    run = step_with("checks.yml", "image", "image_id=")["run"]
    assert 'echo "::notice title=kharness-verified-image::$a"' in run
    lib = (ROOT / "scripts" / "deploy_lib.py").read_text()
    assert 'IMAGE_ANNOTATION = "kharness-verified-image"' in lib


@pytest.mark.parametrize("wf", sorted(WORKFLOWS))
def test_actions_are_pinned_by_commit_sha(wf: str) -> None:
    for jid, job in jobs(wf).items():
        if called(job):
            assert (WF_DIR / called(job)).is_file()  # type: ignore[operator]
            continue
        for s in job.get("steps", []):
            if "uses" in s:
                assert SHA_PIN.match(s["uses"]), (wf, jid, s["uses"])
            if s.get("uses", "").startswith("actions/checkout@"):
                assert s.get("with", {}).get("persist-credentials") is False, (wf, jid)


def test_lint_job_runs_every_static_gate() -> None:
    runs = " ".join(str(s.get("run", "")) for s in steps("checks.yml", "lint"))
    for gate in (
        "ruff check",
        "ruff format --check",
        "mypy",
        "zizmor",
        "shellcheck scripts/deploy_aws.sh",
        "cfn-lint deploy/cloudformation.yaml",
        "python scripts/check_image.py",
    ):
        assert gate in runs, gate


def test_pip_audit_checks_every_lock_file() -> None:
    audit = step_with("checks.yml", "lint", "pip-audit")["run"]
    assert "--require-hashes" in audit
    for lock in ("requirements.lock", "requirements-dev.lock", "requirements-build.lock"):
        assert f"-r {lock}" in audit, lock


def test_test_job_runs_pytest_and_the_licence_check() -> None:
    runs = " ".join(str(s.get("run", "")) for s in steps("checks.yml", "test"))
    assert "python -m pytest" in runs and "scripts/check_licenses.py" in runs and "pip check" in runs


def test_test_job_gates_coverage_and_fails_on_any_warning() -> None:
    import tomllib

    run = step_with("checks.yml", "test", "python -m pytest")["run"]
    assert "--cov=kharness" in run
    m = re.search(r"--cov-fail-under=(\d+)", run)
    assert m and int(m.group(1)) >= 90, run
    pytest_cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert pytest_cfg["filterwarnings"] == ["error"]  # no ignore entry: a warning is fixed where it starts
    lock = (ROOT / "requirements-dev.lock").read_text()
    for pkg in ("pytest-cov", "coverage", "httpx2"):  # httpx2: starlette's TestClient transport, no deprecation
        assert re.search(rf"^{pkg}==[\w.]+ .*\\\n    --hash=sha256:[0-9a-f]{{64}}", lock, re.M), pkg


def test_installs_are_hash_checked() -> None:
    for wf in WORKFLOWS:
        for jid, job in jobs(wf).items():
            for s in job.get("steps", []):
                for line in str(s.get("run", "")).splitlines():
                    if "pip install" in line and " -r " in line:
                        assert "--require-hashes" in line, (wf, jid, line)


# ---------------------------------------------------------------- the image job: reproducible, checked, run


def test_image_job_checks_the_built_image() -> None:
    check = step_with("checks.yml", "image", "scripts/check_image.py --image kharness:repro1")
    assert "--image kharness:repro1" in check["run"]
    outs = jobs("checks.yml")["image"]["outputs"]
    assert outs["image_id"] == "${{ steps.build.outputs.image_id }}"
    assert (
        load("checks.yml")["on"]["workflow_call"]["outputs"]["image_id"]["value"]
        == "${{ jobs.image.outputs.image_id }}"
    )


def _build_step_env(tmp_path: Path, ids: tuple[str, str]) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    log = tmp_path / "docker.log"
    # docker: buildx build records its args; image inspect answers the id of repro1 / repro2
    stub(
        bin_dir,
        "docker",
        f'echo "$*" >> "{log}"\n'
        'case "$1 $2" in\n'
        '  "buildx build") exit 0 ;;\n'
        f'  "image inspect") case "${{@: -1}}" in *repro1) echo "{ids[0]}" ;; *) echo "{ids[1]}" ;; esac ;;\n'
        "esac\n",
    )
    stub(bin_dir, "git", "echo 1700000000\n")
    env = {"GITHUB_OUTPUT": str(tmp_path / "out"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    return env, bin_dir


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_image_job_builds_twice_from_scratch_and_compares_ids(tmp_path: Path) -> None:
    script = jobs("checks.yml")["image"]["steps"][[s.get("id") for s in steps("checks.yml", "image")].index("build")][
        "run"
    ]
    same = "sha256:" + "1" * 64
    env, bin_dir = _build_step_env(tmp_path, (same, same))
    r = run_step(script, env, tmp_path, [bin_dir])
    assert r.returncode == 0, r.stdout + r.stderr
    builds = [ln for ln in (tmp_path / "docker.log").read_text().splitlines() if ln.startswith("buildx build")]
    assert len(builds) == 2
    for b in builds:
        assert "--no-cache" in b and "--provenance=false" in b and "rewrite-timestamp=true" in b
        assert "SOURCE_DATE_EPOCH=1700000000" in b
        assert "--build-arg EXAMPLE_DATA=include" in b  # the deployed demo serves the example: an explicit opt-in
    assert {"name=kharness:repro1" in builds[0], "name=kharness:repro2" in builds[1]} == {True}
    assert f"image_id={same}" in (tmp_path / "out").read_text()

    other = tmp_path / "differ"
    other.mkdir()
    env, bin_dir = _build_step_env(other, (same, "sha256:" + "2" * 64))
    r = run_step(script, env, other, [bin_dir])
    assert r.returncode != 0 and "differ" in r.stdout
    assert "image_id=" not in (other / "out").read_text() if (other / "out").exists() else True


def _smoke_env(tmp_path: Path, ready_code: str) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    stub(bin_dir, "docker", 'case "$1" in run) echo cid ;; logs) echo \'{"msg": "started"}\' ;; esac\n')
    stub(
        bin_dir,
        "curl",
        'for a in "$@"; do last="$a"; done\n'
        'if [[ " $* " == *" -w "* ]]; then printf %s "$STUB_READY"; exit 0; fi\n'
        'case "$last" in */) echo "<html><body></body></html>" ;; *) echo "{}" ;; esac\n',
    )
    real = shutil.which("python3") or "/usr/bin/python3"
    stub(bin_dir, "python3", f'exec "{real}" "$@"\n')
    return {"STUB_READY": ready_code}, bin_dir


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_image_job_asserts_readiness_is_503_without_provider_keys(tmp_path: Path) -> None:
    step = step_with("checks.yml", "image", "/api/ready")
    script = step["run"]
    assert "/api/health" in script
    env, bin_dir = _smoke_env(tmp_path, "503")
    r = run_step(script, env, tmp_path, [bin_dir])
    assert r.returncode == 0, r.stdout + r.stderr
    env, bin_dir = _smoke_env(tmp_path, "200")
    r = run_step(script, env, tmp_path, [bin_dir])
    assert r.returncode != 0 and "expected 503" in r.stdout


# ---------------------------------------------------------------- secrets: gate and dispatched deploy


GATE_KEYS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
)


def _gate(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess, str]:
    script = step_with("ci.yml", "gate", "have_provider_keys")["run"]
    out = tmp_path / "gate-out"
    out.write_text("")
    base = dict.fromkeys((*GATE_KEYS, "KHARNESS_ADMIN_TOKEN_SHA256"), "")
    base.update(GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=str(tmp_path / "summary"), REQUIRE_LIVE="false")
    base.update(env)
    r = run_step(script, base, tmp_path)
    return r, out.read_text()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_gate_reports_missing_secrets_and_fails_a_manual_run_without_keys(tmp_path: Path) -> None:
    r, out = _gate(tmp_path)
    assert r.returncode == 0 and "have_provider_keys=false" in out and "have_aws=false" in out
    r, out = _gate(tmp_path, REQUIRE_LIVE="true")  # a manual run that asked for the live smoke
    assert r.returncode == 1 and "::error::" in r.stdout
    r, out = _gate(tmp_path, ANTHROPIC_API_KEY="k", REQUIRE_LIVE="true")
    assert r.returncode == 0 and "have_provider_keys=true" in out and "have_aws=false" in out
    r, out = _gate(
        tmp_path,
        ANTHROPIC_API_KEY="k",
        AWS_ACCESS_KEY_ID="a",
        AWS_SECRET_ACCESS_KEY="s",
        KHARNESS_ADMIN_TOKEN_SHA256="h",
    )
    assert r.returncode == 0 and "have_aws=true" in out
    r, out = _gate(tmp_path, AWS_ACCESS_KEY_ID="a", AWS_SECRET_ACCESS_KEY="s", KHARNESS_ADMIN_TOKEN_SHA256="h")
    assert "have_aws=false" in out  # no provider key: nothing worth deploying
    assert "inputs.require_live" in jobs("ci.yml")["gate"]["steps"][0]["env"]["REQUIRE_LIVE"]


PROVIDER_KEYS = [p["api_key_env"] for p in json.loads((ROOT / "deploy" / "harness.json").read_text())["providers"]]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("name", PROVIDER_KEYS)
def test_any_one_provider_key_opens_the_live_smoke_and_both_deploys(tmp_path: Path, name: str) -> None:
    r, out = _gate(tmp_path, **{name: "k"})
    assert r.returncode == 0 and "have_provider_keys=true" in out
    aws = {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "s", "KHARNESS_ADMIN_TOKEN_SHA256": "h"}
    r, called_log = _dispatch(tmp_path, "plan", **aws, **{name: "k"})
    assert r.returncode == 0 and called_log.exists()
    # and every step that starts a model or a deploy is handed the secret of that name
    users = [step_with("ci.yml", "gate", "have_provider_keys"), step_with("ci.yml", "live-smoke", "kharness")]
    users += [s for wf, j in deploy_jobs() for s in steps(wf, j) if "./scripts/deploy_aws.sh" in str(s.get("run", ""))]
    assert len(users) >= 4
    assert all(s["env"].get(name) == f"${{{{ secrets.{name} }}}}" for s in users)


def _dispatch(tmp_path: Path, mode: str, **env: str) -> tuple[subprocess.CompletedProcess, Path]:
    script = next(s for s in steps("deploy-aws.yml", "deploy") if s.get("id") == "deploy")["run"]
    work = tmp_path / f"w-{mode}-{len(list(tmp_path.iterdir()))}"
    (work / "scripts").mkdir(parents=True)
    called_log = work / "called"
    stub(
        work / "scripts",
        "deploy_aws.sh",
        f'echo "$* image=${{KHARNESS_EXPECT_IMAGE_ID:-}} archive=${{KHARNESS_IMAGE_ARCHIVE:-}}" >> "{called_log}"\n',
    )
    archive = work / "image.tar"
    archive.write_bytes(b"x")
    base = dict.fromkeys((*GATE_KEYS, "KHARNESS_ADMIN_TOKEN_SHA256"), "")
    base.update(MODE=mode, TAG_INPUT="", GITHUB_SHA="a" * 40, VERIFIED_IMAGE_ID="", IMAGE_ARCHIVE=str(archive))
    base.update(env)
    return run_step(script, base, work), called_log


ALL_SECRETS = {
    "AWS_ACCESS_KEY_ID": "a",
    "AWS_SECRET_ACCESS_KEY": "s",
    "KHARNESS_ADMIN_TOKEN_SHA256": "h",
    "OPENAI_API_KEY": "k",
}


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("mode", ["plan", "apply", "rollback"])
def test_dispatched_deploy_fails_without_secrets(tmp_path: Path, mode: str) -> None:
    r, called_log = _dispatch(tmp_path, mode)
    assert r.returncode == 1 and "::error::missing secrets" in r.stdout
    assert "AWS_ACCESS_KEY_ID" in r.stdout and "AWS_SECRET_ACCESS_KEY" in r.stdout
    assert not called_log.exists()  # the deploy script never ran
    if mode != "rollback":
        r, called_log = _dispatch(tmp_path, mode, AWS_ACCESS_KEY_ID="a", AWS_SECRET_ACCESS_KEY="s")
        assert r.returncode == 1 and "KHARNESS_ADMIN_TOKEN_SHA256" in r.stdout and "a provider key" in r.stdout
        assert not called_log.exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_dispatched_deploy_runs_with_secrets_and_applies_only_the_verified_image(tmp_path: Path) -> None:
    r, called_log = _dispatch(tmp_path, "plan", **ALL_SECRETS)
    assert r.returncode == 0, r.stdout + r.stderr
    assert called_log.read_text().strip() == "plan image= archive="
    r, called_log = _dispatch(tmp_path, "rollback", AWS_ACCESS_KEY_ID="a", AWS_SECRET_ACCESS_KEY="s")
    assert r.returncode == 0 and called_log.read_text().startswith("rollback")
    r, called_log = _dispatch(tmp_path, "apply", **ALL_SECRETS)  # no verified image id: refused
    assert r.returncode == 1 and "no verified image" in r.stdout and not called_log.exists()
    image_id = "sha256:" + "c" * 64
    r, called_log = _dispatch(tmp_path, "apply", VERIFIED_IMAGE_ID=image_id, **ALL_SECRETS)
    assert r.returncode == 0, r.stdout + r.stderr
    archive = called_log.parent / "image.tar"
    # apply deploys this run's image: the archive the image job saved, with its id; never a previously verified tag
    assert called_log.read_text().strip() == f"apply image={image_id} archive={archive}"


def test_dispatched_apply_hands_the_script_this_runs_image_archive() -> None:
    """Without KHARNESS_IMAGE_ARCHIVE the script would deploy whatever image a previous run verified under the tag:
    the apply branch of deploy-aws.yml must pass this run's archive (and its verified id) to deploy_aws.sh."""
    script = next(s for s in steps("deploy-aws.yml", "deploy") if s.get("id") == "deploy")["run"]
    apply_branch = re.search(r"^\s*apply\)(.*?);;", script, re.S | re.M)
    assert apply_branch is not None, script
    body = apply_branch.group(1)
    assert 'KHARNESS_IMAGE_ARCHIVE="$IMAGE_ARCHIVE"' in body
    assert 'KHARNESS_EXPECT_IMAGE_ID="$VERIFIED_IMAGE_ID"' in body
    assert "./scripts/deploy_aws.sh apply" in body
    assert '[ -f "$IMAGE_ARCHIVE" ]' in body  # a missing archive fails the step before the script runs


def test_deploy_steps_verify_the_image_id() -> None:
    ci_env = next(s for s in steps("ci.yml", "deploy") if s.get("id") == "deploy")["env"]
    assert ci_env["KHARNESS_EXPECT_IMAGE_ID"] == "${{ needs.checks.outputs.image_id }}"
    assert ci_env["KHARNESS_IMAGE_ARCHIVE"].endswith("kharness-image.tar")
    dispatch_env = next(s for s in steps("deploy-aws.yml", "deploy") if s.get("id") == "deploy")["env"]
    assert dispatch_env["VERIFIED_IMAGE_ID"] == "${{ needs.checks.outputs.image_id }}"
    # the archive the deploy job downloads is the one the image job saved
    for wf in ("ci.yml", "deploy-aws.yml"):
        dl = [s for s in steps(wf, "deploy") if str(s.get("uses", "")).startswith("actions/download-artifact@")]
        assert dl and dl[0]["with"]["name"] == "kharness-image", wf
    up = [s for s in steps("checks.yml", "image") if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    assert up and up[0]["with"]["name"] == "kharness-image" and up[0]["if"] == "inputs.save_image"
    # and deploy_aws.sh refuses an archive whose id differs (tests/test_deploy_script.py exercises it)
    assert "KHARNESS_EXPECT_IMAGE_ID" in (ROOT / "scripts" / "deploy_aws.sh").read_text()


LIVE_SMOKE_MIN_SCORE = 0.9  # the scored question set must keep at least this score on the real providers


def test_live_smoke_minimum_score_is_pinned_and_positive() -> None:
    run = step_with("ci.yml", "live-smoke", "kharness eval")["run"]
    scores = re.findall(r"--min-score[ =]([0-9.]+)", run)
    assert len(scores) == 1, run
    assert float(scores[0]) == LIVE_SMOKE_MIN_SCORE
    assert float(scores[0]) > 0
    assert "--questions example/questions.json" in run


@pytest.mark.parametrize(("smoke", "scored"), [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_live_smoke_scores_the_set_even_when_the_first_question_fails(tmp_path, smoke: int, scored: int) -> None:
    tool = tmp_path / "kharness"
    tool.write_text(
        f'#!/bin/bash\necho "$1" >> {tmp_path}/calls\ncase $1 in smoke) exit {smoke};; eval) exit {scored};; esac\n'
    )
    tool.chmod(0o755)
    run = step_with("ci.yml", "live-smoke", "kharness eval")["run"]
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    code = subprocess.run(["bash", "-e", "-c", run], env=env, cwd=tmp_path, check=False).returncode
    assert (tmp_path / "calls").read_text().split() == ["check-config", "smoke", "eval"]
    assert code == (1 if smoke or scored else 0)


@pytest.mark.parametrize("keys", [True, False])
@pytest.mark.parametrize("aws", [True, False])
@pytest.mark.parametrize("scan", ["passed", "failed"])
@pytest.mark.parametrize("event", ["pull_request", "push", "workflow_dispatch"])
def test_live_smoke_spends_money_only_by_hand_or_before_a_deploy(event: str, scan: str, aws: bool, keys: bool) -> None:
    said = " ".join(jobs("ci.yml")["live-smoke"]["if"].split())
    for name, value in {
        "github.event_name": event,
        "needs.gate.outputs.have_aws": str(aws).lower(),
        "needs.checks.outputs.image_scan": scan,
        "needs.gate.outputs.have_provider_keys": str(keys).lower(),
    }.items():
        said = said.replace(name, repr(value))
    runs = eval(said.replace("&&", "and").replace("||", "or"), {"__builtins__": {}})  # noqa: S307
    assert runs is (keys and (event == "workflow_dispatch" or (event == "push" and aws and scan == "passed")))


def test_image_job_saves_the_image_the_deploy_jobs_consume() -> None:
    """Every caller that deploys asks checks.yml to save the image; the image job saves the image it checked; each
    deploy job downloads that artifact and hands exactly that archive to deploy_aws.sh."""
    assert jobs("ci.yml")["checks"]["with"]["save_image"] == (
        "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' }}"
    )
    deploy_if = jobs("ci.yml")["deploy"]["if"]
    assert "github.event_name == 'push'" in deploy_if and "github.ref == 'refs/heads/main'" in deploy_if
    assert jobs("deploy-aws.yml")["checks"]["with"]["save_image"] == "${{ inputs.mode == 'apply' }}"
    image_steps = steps("checks.yml", "image")
    checked = step_with("checks.yml", "image", "check_image.py --image")["run"]
    save = next(s for s in image_steps if "docker save" in str(s.get("run", "")))
    assert save["if"] == "inputs.save_image"
    saved_image = re.search(r"docker save (\S+) -o (\S+)", save["run"])
    assert saved_image is not None
    assert saved_image.group(1) in checked  # the image that passed the checks is the one saved
    assert "image_id=$a" in step_with("checks.yml", "image", "image_id=")["run"]
    assert "inspect --format '{{.Id}}' kharness:repro1" in step_with("checks.yml", "image", "image_id=")["run"]
    up = next(s for s in image_steps if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert up["if"] == "inputs.save_image" and up["with"]["path"] == saved_image.group(2)
    assert up["with"]["if-no-files-found"] == "error"
    for wf, archive_var in (("ci.yml", "KHARNESS_IMAGE_ARCHIVE"), ("deploy-aws.yml", "IMAGE_ARCHIVE")):
        dl = next(s for s in steps(wf, "deploy") if str(s.get("uses", "")).startswith("actions/download-artifact@"))
        assert dl["with"]["name"] == up["with"]["name"]
        env = next(s for s in steps(wf, "deploy") if s.get("id") == "deploy")["env"]
        assert env[archive_var] == dl["with"]["path"] + "/" + saved_image.group(2), wf
    assert "if" not in next(
        s for s in steps("ci.yml", "deploy") if str(s.get("uses", "")).startswith("actions/download-artifact@")
    )
    dispatch_dl = next(
        s for s in steps("deploy-aws.yml", "deploy") if str(s.get("uses", "")).startswith("actions/download-artifact@")
    )
    assert dispatch_dl["if"] == "inputs.mode == 'apply'"


def test_apply_deploys_only_ci_verified_digests() -> None:
    """The deploy steps hand deploy_aws.sh the verified image id; the script records and checks verified digests."""
    script = (ROOT / "scripts" / "deploy_aws.sh").read_text()
    for needle in (
        "verified_param",
        "verified_by_ci",
        "verify_ci_run",
        "verify-run",
        "manifest-config",
        "GITHUB_RUN_ID",
        "no CI run verified",
    ):
        assert needle in script, needle
    assert "KHARNESS_LOCAL_IMAGE" not in script and "buildx build" not in script  # nothing unverified is built
    dispatch = next(s for s in steps("deploy-aws.yml", "deploy") if s.get("id") == "deploy")["run"]
    assert 'KHARNESS_EXPECT_IMAGE_ID="$VERIFIED_IMAGE_ID"' in dispatch
    readme = (ROOT / "README.md").read_text()
    assert "/deploy/verified/" in readme


def test_workflow_tests_run_in_the_normal_suite() -> None:
    assert os.path.basename(__file__).startswith("test_")
    assert "python -m pytest" in step_with("checks.yml", "test", "python -m pytest")["run"]


# ---------------------------------------------------------------- image vulnerability scan


def _image_step(name_part: str) -> dict[str, Any]:
    found = [s for s in steps("checks.yml", "image") if name_part in str(s.get("name", ""))]
    assert len(found) == 1, name_part
    return found[0]


def test_image_job_scans_the_built_image_before_it_is_run_or_saved() -> None:
    ids = [s.get("id") or s.get("name") for s in steps("checks.yml", "image")]
    install = _image_step("install the image scanner")
    scan = _image_step("vulnerability scan")
    order = [str(s.get("name", s.get("id"))) for s in steps("checks.yml", "image")]
    assert ids.index("build") < order.index(install["name"]) < order.index(scan["name"])
    assert order.index(scan["name"]) < order.index("save the verified image")
    env = install["env"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", env["TRIVY_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", env["TRIVY_SHA256"])
    assert "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/" in install["run"]
    assert "sha256sum --check --strict" in install["run"]
    args = scan["run"]
    for flag in ("--severity HIGH,CRITICAL", "--ignore-unfixed", "--exit-code 1", "kharness:repro1"):
        assert flag in args, flag
    assert jobs("checks.yml")["image"]["outputs"]["image_scan"] == "${{ steps.scan.outputs.result }}"
    assert load("checks.yml")["on"]["workflow_call"]["outputs"]["image_scan"]["value"] == (
        "${{ jobs.image.outputs.image_scan }}"
    )


def test_every_deploy_job_requires_the_passed_scan() -> None:
    found = deploy_jobs()
    assert {wf for wf, _ in found} == {"ci.yml", "deploy-aws.yml"}
    for wf, jid in found:
        job = jobs(wf)[jid]
        assert "checks" in needs(job) and called(jobs(wf)["checks"]) == "checks.yml", (wf, jid)
        assert "needs.checks.outputs.image_scan == 'passed'" in " ".join(str(job.get("if", "")).split()), (wf, jid)


def _scanner_install_env(tmp_path: Path, payload: bytes, sha: str) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    (tmp_path / "payload").write_bytes(payload)
    stub(bin_dir, "curl", f'while [ "$1" != "-o" ]; do shift; done; cp "{tmp_path}/payload" "$2"\n')
    stub(
        bin_dir,
        "tar",
        'while [ "$1" != "-C" ]; do shift; done; printf "#!/bin/bash\\necho trivy 0\\n" > "$2/trivy"; chmod +x "$2/trivy"\n',
    )
    env = dict(_image_step("install the image scanner")["env"])
    env.update({"RUNNER_TEMP": str(tmp_path), "TRIVY_SHA256": sha})
    return env, bin_dir


@pytest.mark.parametrize("payload", [b"a tampered archive", b"another download"])
def test_scanner_install_refuses_an_archive_whose_checksum_differs(tmp_path: Path, payload: bytes) -> None:
    import hashlib

    script = _image_step("install the image scanner")["run"]
    env, bin_dir = _scanner_install_env(tmp_path, payload, "0" * 64)
    r = run_step(script, env, tmp_path, [bin_dir])
    assert r.returncode != 0 and not (tmp_path / "trivy" / "trivy").exists()
    ok = tmp_path / "ok"
    ok.mkdir()
    env, bin_dir = _scanner_install_env(ok, payload, hashlib.sha256(payload).hexdigest())
    r = run_step(script, env, ok, [bin_dir])
    assert r.returncode == 0, r.stdout + r.stderr
    assert (ok / "trivy" / "trivy").exists()


@pytest.mark.parametrize(("status", "passed"), [(0, True), (1, False)])
def test_scan_step_reports_passed_only_when_the_scanner_finds_nothing(
    tmp_path: Path, status: int, passed: bool
) -> None:
    script = _image_step("vulnerability scan")["run"]
    (tmp_path / "trivy").mkdir()
    stub(tmp_path / "trivy", "trivy", f'echo "$@" > "{tmp_path}/args"; exit {status}\n')
    out = tmp_path / "out"
    r = run_step(script, {"RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(out)}, tmp_path)
    assert (r.returncode == 0) is passed
    assert ("result=passed" in (out.read_text() if out.exists() else "")) is passed
    assert "--exit-code 1" in (tmp_path / "args").read_text()
