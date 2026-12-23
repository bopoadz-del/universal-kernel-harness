"""scripts/deploy_aws.sh (ECS Fargate via CloudFormation) against stubbed aws, docker and curl (tests/stubs)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_aws.sh"
LIB = ROOT / "scripts" / "deploy_lib.py"
STUBS = ROOT / "tests" / "stubs"
TOKEN_HASH = hashlib.sha256(b"deploy-test").hexdigest()
SECRET_KEY = "sk-test-not-a-real-key-9f8e7d"
REPO = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/kernel-harness"
ARCHIVE_ID = "sha256:" + "a" * 64


def digest(n: int) -> str:
    return "sha256:" + f"{n:x}" * 64


def _load_lib() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("deploy_lib", LIB)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


deploy_lib = _load_lib()
# the repository the committed pyproject.toml names: the only one whose CI runs may vouch for an image
SLUG = deploy_lib.repo_slug((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
# the commit the CI run is for: deploy_aws.sh requires the checkout to be at it (and to be a git checkout at all);
# read the way the script reads it, whoever owns the checkout
HEAD_SHA = subprocess.run(
    ["git", "-c", f"safe.directory={ROOT.resolve()}", "-C", str(ROOT), "rev-parse", "HEAD"],
    capture_output=True,
    text=True,
    check=True,
).stdout.strip()
GH_TOKEN = "ghs-test-token-not-real"
CI_RUN = 4242


def ci_run(
    run_id: int,
    image_id: str,
    sha: str = HEAD_SHA,
    *,
    repo: str = SLUG,
    head_repo: str | None = None,
    event: str = "push",
    conclusion: str | None = None,
    job_conclusion: str = "success",
    job_name: str = "checks / image",
    annotated: str | None = None,
) -> dict[str, Any]:
    """The GitHub API answers for one CI run (curl stub, st["github"]): the run, its jobs, the image job's annotations."""
    job_id = run_id * 10
    run = {
        "id": run_id,
        "html_url": f"https://github.com/{repo}/actions/runs/{run_id}",
        "repository": {"full_name": repo},
        "head_repository": {"full_name": head_repo or repo},
        "event": event,
        "head_sha": sha,
        "status": "in_progress" if conclusion is None else "completed",
        "conclusion": conclusion,
    }
    jobs = {
        "total_count": 2,
        "jobs": [
            {"id": job_id - 1, "run_id": run_id, "name": "checks / test", "conclusion": "success", "head_sha": sha},
            {"id": job_id, "run_id": run_id, "name": job_name, "conclusion": job_conclusion, "head_sha": sha},
        ],
    }
    notes = [
        {"title": "kharness-verified-image", "message": annotated or image_id, "annotation_level": "notice"},
        {"title": "other", "message": "sha256:" + "f" * 64, "annotation_level": "notice"},
    ]
    return {
        f"repos/{SLUG}/actions/runs/{run_id}": run,
        f"repos/{SLUG}/actions/runs/{run_id}/jobs?per_page=100": jobs,
        f"repos/{SLUG}/check-runs/{job_id}/annotations?per_page=100": notes,
    }


def record_of(image_id: str, run_id: int, sha: str = HEAD_SHA) -> str:
    return f"image={image_id} run=https://github.com/{SLUG}/actions/runs/{run_id} commit={sha}"


pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


class Env:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for tool in ("aws", "docker", "curl"):
            # copied, not linked: the checkout may sit on a noexec mount
            shutil.copy(STUBS / tool, self.bin / tool)
            (self.bin / tool).chmod(0o755)
        # the stubs are python scripts: make sure "python3" on PATH is this interpreter
        # (a wrapper, not a symlink, so a virtualenv interpreter still finds its packages)
        (self.bin / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (self.bin / "python3").chmod(0o755)
        self.state = tmp / "state.json"
        self.log = tmp / "calls.jsonl"
        self.log.touch()
        self.archive = tmp / "image.tar"
        self.archive.write_bytes(b"not really a tar")
        self.set_state(
            {
                "repos": [],
                "images": {},
                "params": {},
                "stack": None,
                "archive": {"name": "kharness:repro1", "id": ARCHIVE_ID},
                # the CI run the default environment names: GitHub confirms it verified the archive's image
                "github": ci_run(CI_RUN, ARCHIVE_ID),
            }
        )

    def add_runs(self, *runs: dict[str, Any]) -> None:
        st = self.get_state()
        for r in runs:
            st.setdefault("github", {}).update(r)
        self.set_state(st)

    def set_state(self, st: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(st))

    def get_state(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def update_state(self, **kw: Any) -> None:
        st = self.get_state()
        st.update(kw)
        self.set_state(st)

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]

    def aws_ops(self) -> list[str]:
        return [
            " ".join(c["argv"][: 3 if c["argv"][1] == "wait" else 2])
            for c in self.calls()
            if "argv" in c and c["argv"] != ["--version"]
        ]

    def docker_ops(self) -> list[str]:
        return [
            c["docker"][0] if c["docker"][0] != "buildx" else "buildx " + c["docker"][1]
            for c in self.calls()
            if "docker" in c
        ]

    def curls(self) -> list[list[str]]:
        """curl calls other than GitHub API reads (the readiness gate)."""
        return [c["curl"] for c in self.calls() if "curl" in c and not c["curl"][-1].startswith("https://api.github")]

    def github_reads(self) -> list[str]:
        return [c["curl"][-1] for c in self.calls() if "curl" in c and c["curl"][-1].startswith("https://api.github")]

    def run(self, *args: str, script: Path = SCRIPT, **env: str) -> subprocess.CompletedProcess[str]:
        base = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "STUB_STATE": str(self.state),
            "STUB_LOG": str(self.log),
            "AWS_REGION": "eu-central-1",
            "KHARNESS_ADMIN_TOKEN_SHA256": TOKEN_HASH,
            "ANTHROPIC_API_KEY": SECRET_KEY,
            "IMAGE_TAG": "abc123",
            "KHARNESS_IMAGE_ARCHIVE": str(self.archive),
            "KHARNESS_EXPECT_IMAGE_ID": ARCHIVE_ID,
            # the CI run that verified the archive: deploy_aws.sh trusts it only once the GitHub API (curl stub)
            # confirms it
            "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": str(CI_RUN),
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": SLUG,
            "GITHUB_SHA": HEAD_SHA,
            "GITHUB_TOKEN": GH_TOKEN,
            "KHARNESS_POLL_SECONDS": "0",
            "KHARNESS_STATE_DIR": str(self.tmp / "kstate"),
            # these tests deploy without a certificate; the refusal itself is tested with this unset
            "KHARNESS_ALLOW_HTTP": "1",
        }
        base.update(env)
        base = {k: v for k, v in base.items() if v != "<unset>"}
        return subprocess.run(
            ["bash", str(script), *args], env=base, capture_output=True, text=True, timeout=120, check=False
        )

    def stack_params(self) -> dict[str, str]:
        return self.get_state()["stack"]["Parameters"]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def verified_record(digest_: str) -> str:
    return "/kernel-harness/deploy/verified/" + digest_.replace(":", "-")


def deployed(
    env: Env, tags: dict[str, str], current: str, verified: tuple[str, ...] | None = None, **params: str
) -> None:
    """A stack that already runs REPO@tags[current].

    Every tag's digest is on the verified record (a CI run verified it) unless `verified` names the tags that are;
    the image tagged abc123 (IMAGE_TAG in these tests) is the archive's image, any other a different image.
    """
    base = {
        "ImageUri": f"{REPO}@{tags[current]}",
        "VpcId": "vpc-0abc",
        "SubnetIds": "subnet-0aaa,subnet-0bbb",
        "CertificateArn": "",
        "DomainName": "",
        "HealthCheckPath": "/api/ready",
        "ConfigPath": "/app/deploy/harness.json",
        "Cpu": "1024",
        "Memory": "2048",
        "AllowedCidr": "0.0.0.0/0",
        "LogRetentionDays": "30",
        "AnthropicKey": "true",
        "OpenAIKey": "false",
        "GeminiKey": "false",
    }
    base.update(params)
    ok = tags if verified is None else {t: tags[t] for t in verified}
    image_ids = {
        d: ARCHIVE_ID if t == "abc123" else "sha256:" + f"{n + 1:x}" * 64 for n, (t, d) in enumerate(tags.items())
    }
    # each verified digest was verified by its own CI run (5000 + n), which GitHub confirms
    runs = {d: 5000 + n for n, d in enumerate(ok.values())}
    env.update_state(
        repos=["kernel-harness"],
        images={"kernel-harness": tags},
        image_ids=image_ids,
        params={verified_record(d): {"Type": "String", "Value": record_of(image_ids[d], runs[d])} for d in ok.values()},
        stack={"StackStatus": "UPDATE_COMPLETE", "Parameters": base},
    )
    env.add_runs(*(ci_run(runs[d], image_ids[d], conclusion="success") for d in ok.values()))


# ---------------------------------------------------------------- apply


def test_create_from_nothing_deploys_the_archive_by_digest(env: Env) -> None:
    r = env.run("apply", KHARNESS_EXPECT_IMAGE_ID=ARCHIVE_ID)
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["repos"] == ["kernel-harness"]
    pushed = st["images"]["kernel-harness"]["abc123"]
    p = env.stack_params()
    assert st["stack"]["StackStatus"] == "CREATE_COMPLETE"
    assert p["ImageUri"] == f"{REPO}@{pushed}"  # by digest, never by tag
    assert p["VpcId"] == "vpc-0abc"
    assert p["SubnetIds"] == "subnet-0aaa,subnet-0bbb"  # one default subnet per zone, two zones
    assert p["HealthCheckPath"] == "/api/ready"
    assert (p["AnthropicKey"], p["OpenAIKey"], p["GeminiKey"]) == ("true", "false", "false")
    assert p["CertificateArn"] == ""
    assert st["params"]["/kernel-harness/ANTHROPIC_API_KEY"] == {"Type": "SecureString", "Value": SECRET_KEY}
    assert st["params"]["/kernel-harness/deploy/current-image"]["Value"] == p["ImageUri"]
    assert "/kernel-harness/deploy/previous-image" not in st["params"]
    # the archive was loaded, checked, tagged and pushed; nothing was built here
    # (image inspect: id, then config; run: the image-contents probe of scripts/check_image.py)
    assert env.docker_ops() == ["version", "load", "image", "image", "run", "login", "tag", "push"]
    ops = env.aws_ops()
    assert ops.index("cloudformation create-change-set") < ops.index("cloudformation execute-change-set")
    assert "cloudformation wait stack-create-complete" in ops
    assert "ecs wait services-stable" in ops
    creates = [c for c in env.calls() if c.get("argv", [])[:2] == ["cloudformation", "create-change-set"]]
    assert creates[0]["argv"][creates[0]["argv"].index("--change-set-type") + 1] == "CREATE"
    assert creates[0]["template_chars"] > 1000
    assert "CAPABILITY_IAM" in creates[0]["argv"]
    # the readiness gate hits the load balancer's /api/ready
    assert [c[-1] for c in env.curls()] == ["http://kh-alb-1.eu-central-1.elb.amazonaws.com/api/ready"]
    assert "DESTRUCTIVE" not in r.stdout


PROVIDER_KEYS = [
    p["api_key_env"]
    for p in json.loads((ROOT / "deploy" / "harness.json").read_text())["providers"]
    if p["api_key_env"]
]


@pytest.mark.parametrize("name", PROVIDER_KEYS)
def test_any_one_provider_key_is_enough_and_reaches_the_service(env: Env, name: str) -> None:
    r = env.run("apply", **{"ANTHROPIC_API_KEY": "<unset>", name: "the-only-key"})
    assert r.returncode == 0, r.stderr
    assert "the-only-key" not in r.stdout + r.stderr
    st = env.get_state()
    held = {k for k in st["params"] if k.endswith("_API_KEY")}
    assert held == {f"/kernel-harness/{name}"}
    assert st["params"][f"/kernel-harness/{name}"] == {"Type": "SecureString", "Value": "the-only-key"}
    # the template gives the task that secret when, and only when, the flag the script turned on is "true"
    lines = (ROOT / "deploy" / "cloudformation.yaml").read_text().splitlines()
    at = lines.index(next(ln for ln in lines if ln.strip() == f"- Name: {name}"))
    assert lines[at + 1].strip().endswith(f"parameter/${{AWS::StackName}}/{name}")
    condition = lines[at - 1].strip().removeprefix("- ")
    flag = re.search(rf'^  {condition}: !Equals \[!Ref (\w+), "true"\]$', "\n".join(lines), re.M)
    assert flag is not None
    flags = {k: v for k, v in env.stack_params().items() if k.endswith("Key")}
    assert len(flags) == len(PROVIDER_KEYS) and [k for k, v in flags.items() if v == "true"] == [flag[1]]


def test_apply_refuses_an_archive_that_is_not_the_verified_image(env: Env) -> None:
    # the CI run verified another image than the one claimed: GitHub's answer refuses it before anything is loaded
    r = env.run("apply", KHARNESS_EXPECT_IMAGE_ID="sha256:" + "b" * 64)
    assert r.returncode == 1
    assert "GitHub does not confirm" in r.stderr and "verified sha256:" + "a" * 64 in r.stderr
    assert "load" not in env.docker_ops()
    # the run did verify the claimed image, but the archive holds another one
    env.add_runs(ci_run(CI_RUN, "sha256:" + "b" * 64))
    r = env.run("apply", KHARNESS_EXPECT_IMAGE_ID="sha256:" + "b" * 64)
    assert r.returncode == 1
    assert "not the verified image" in r.stderr
    assert "push" not in env.docker_ops()
    assert env.get_state()["stack"] is None


def test_apply_refuses_an_image_that_fails_the_image_checks(env: Env) -> None:
    env.update_state(image_config={"User": "0", "Healthcheck": None})
    r = env.run("apply")
    assert r.returncode == 1
    assert "failed the image checks" in r.stderr
    assert "push" not in env.docker_ops()


def test_apply_records_the_digest_it_pushed_as_verified_by_the_ci_run(env: Env) -> None:
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    pushed = st["images"]["kernel-harness"]["abc123"]
    record = st["params"][verified_record(pushed)]["Value"]
    assert record == record_of(ARCHIVE_ID, CI_RUN)
    # the run URL comes from the GitHub API's answer, not from the environment
    assert f"repos/{SLUG}/actions/runs/{CI_RUN}" in " ".join(env.github_reads())
    puts = [c["argv"] for c in env.calls() if c.get("argv", [])[:2] == ["ssm", "put-parameter"]]
    record_put = next(i for i, a in enumerate(puts) if verified_record(pushed) in a)
    changes = [c["argv"] for c in env.calls() if c.get("argv", [])[:2] == ["cloudformation", "create-change-set"]]
    assert record_put >= 0 and changes  # recorded, then deployed


def test_apply_without_archive_deploys_only_a_verified_tag(env: Env) -> None:
    no_archive = {"KHARNESS_IMAGE_ARCHIVE": "<unset>", "KHARNESS_EXPECT_IMAGE_ID": "<unset>"}
    # nothing is built here: a tag that is not in ECR is refused
    r = env.run("apply", **no_archive)
    assert r.returncode == 2 and "not in ECR" in r.stderr
    assert not [c for c in env.calls() if "docker" in c]
    # a tag in ECR that no CI run verified is refused before the stack is touched
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1", verified=("old1",))
    r = env.run("apply", **no_archive)
    assert r.returncode == 2 and "no CI run verified" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    assert "cloudformation create-change-set" not in env.aws_ops()
    # once a CI run verified it, the same tag deploys, with nothing loaded, built or pushed
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    r = env.run("apply", **no_archive)
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"
    assert not [c for c in env.calls() if "docker" in c]


def test_manual_apply_with_an_existing_tag_of_another_image_is_refused(env: Env) -> None:
    """deploy-aws apply with an image_tag already in ECR: the tag must hold the image this run verified."""
    deployed(env, {"old1": digest(1), "v9": digest(9)}, current="old1")
    r = env.run("apply", IMAGE_TAG="v9")
    assert r.returncode == 1
    assert "not the image this CI run verified" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    assert "cloudformation create-change-set" not in env.aws_ops()
    assert "push" not in env.docker_ops()


def test_manual_apply_stops_when_the_tag_manifest_cannot_be_read(env: Env) -> None:
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    env.update_state(ecr_manifest_unreadable=True)
    r = env.run("apply")
    assert r.returncode == 1 and "cannot read the manifest" in r.stderr
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_an_archive_is_deployed_only_from_the_ci_run_that_verified_it(env: Env) -> None:
    r = env.run("apply", GITHUB_ACTIONS="<unset>", GITHUB_RUN_ID="<unset>")
    assert r.returncode == 2 and "only by the CI run that verified it" in r.stderr
    r = env.run("apply", KHARNESS_EXPECT_IMAGE_ID="<unset>")
    assert r.returncode == 2 and "KHARNESS_EXPECT_IMAGE_ID" in r.stderr
    assert not [c for c in env.calls() if c.get("docker", [""])[0] in ("load", "push")]
    assert env.get_state()["stack"] is None


def test_rollback_refuses_a_digest_no_ci_run_verified(env: Env) -> None:
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2", verified=("v2",))
    r = env.run("rollback", "v1")
    assert r.returncode == 2 and "no CI run verified" in r.stderr
    env.update_state(
        params={"/kernel-harness/deploy/previous-image": {"Type": "String", "Value": f"{REPO}@{digest(1)}"}}
    )
    r = env.run("rollback")
    assert r.returncode == 2 and "no CI run verified" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_secrets_never_on_command_line_and_files_are_private(env: Env) -> None:
    r = env.run("apply", OPENAI_API_KEY="sk-other-secret-123")
    assert r.returncode == 0, r.stderr
    calls = env.calls()
    for c in calls:
        flat = json.dumps(c.get("argv", c.get("docker", c.get("curl"))))
        assert SECRET_KEY not in flat
        assert "sk-other-secret-123" not in flat
        assert TOKEN_HASH not in flat
    puts = [c for c in calls if c.get("argv", [])[:2] == ["ssm", "put-parameter"] and "input" in c]
    assert {p["input"]["Name"] for p in puts} == {
        "/kernel-harness/KHARNESS_ADMIN_TOKEN_SHA256",
        "/kernel-harness/ANTHROPIC_API_KEY",
        "/kernel-harness/OPENAI_API_KEY",
    }
    assert all(p["cli-input-json_mode"] == "0o600" for p in puts)
    params = [c for c in calls if "parameters" in c]
    assert params and all(c["parameters_mode"] == "0o600" for c in params)
    assert all(SECRET_KEY not in json.dumps(c["parameters"]) for c in params)
    assert env.stack_params()["OpenAIKey"] == "true"
    assert SECRET_KEY not in r.stdout + r.stderr


def test_update_records_previous_image_and_reuses_existing_tag(env: Env) -> None:
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"
    assert st["params"]["/kernel-harness/deploy/previous-image"]["Value"] == f"{REPO}@{digest(1)}"
    assert st["params"]["/kernel-harness/deploy/current-image"]["Value"] == f"{REPO}@{digest(2)}"
    # tag already in ECR (immutable): the archive is loaded only to confirm it is the image ECR holds; nothing pushed
    assert "push" not in env.docker_ops() and "buildx build" not in env.docker_ops()
    assert any(c.get("argv", [])[:2] == ["ecr", "batch-get-image"] for c in env.calls())
    assert verified_record(digest(2)) in st["params"]
    assert "Replace" in r.stdout and "TaskDefinition" in r.stdout
    assert "cloudformation wait stack-update-complete" in env.aws_ops()


def test_apply_twice_is_idempotent(env: Env) -> None:
    assert env.run("apply").returncode == 0
    before = env.get_state()["images"]
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["images"] == before  # pushed once
    assert "nothing to change in the stack" in r.stdout
    assert "cloudformation execute-change-set" not in env.aws_ops()[len(env.aws_ops()) // 2 :]
    assert "/kernel-harness/deploy/previous-image" not in st["params"]  # same image: nothing to roll back to
    assert st["change_sets"] == {}


def test_resumes_after_an_interrupted_run(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    st = env.get_state()
    st["stack"].update(StackStatus="UPDATE_IN_PROGRESS", busy=3)
    st["change_sets"] = {"kharness-apply-1-1": {"type": "UPDATE", "params": {}, "changes": [{}]}}
    env.set_state(st)
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    assert "deleted leftover change set kharness-apply-1-1" in r.stdout
    assert env.stack_params()["ImageUri"].startswith(f"{REPO}@sha256:")


def test_failed_create_is_deleted_and_recreated(env: Env) -> None:
    env.update_state(stack={"StackStatus": "ROLLBACK_COMPLETE", "Parameters": {}})
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    ops = env.aws_ops()
    assert ops.index("cloudformation delete-stack") < ops.index("cloudformation create-change-set")
    assert env.get_state()["stack"]["StackStatus"] == "CREATE_COMPLETE"


def test_update_rollback_failed_stops_with_instructions(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    st = env.get_state()
    st["stack"]["StackStatus"] = "UPDATE_ROLLBACK_FAILED"
    env.set_state(st)
    r = env.run("apply")
    assert r.returncode == 1
    assert "continue-update-rollback" in r.stderr


def test_destructive_change_to_state_is_refused(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    env.update_state(
        extra_changes=[
            {
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "True",
                    "LogicalResourceId": "FileSystem",
                    "ResourceType": "AWS::EFS::FileSystem",
                }
            }
        ]
    )
    r = env.run("apply")
    assert r.returncode == 1
    assert "DESTRUCTIVE Replace" in r.stdout and "FileSystem" in r.stdout
    assert "KHARNESS_ALLOW_DESTRUCTIVE=1" in r.stderr
    assert "cloudformation execute-change-set" not in env.aws_ops()
    assert env.get_state()["change_sets"] == {}  # the refused change set was deleted
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 0, r.stderr


def test_failed_stack_update_fails_the_deploy(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    env.update_state(fail_execute=True)
    r = env.run("apply")
    assert r.returncode == 1
    assert "did not reach" in r.stderr and "UPDATE_ROLLBACK_COMPLETE" in r.stderr
    assert "/kernel-harness/deploy/current-image" not in env.get_state()["params"]


def test_unstable_service_fails_the_deploy(env: Env) -> None:
    env.update_state(ecs_unstable=True)
    r = env.run("apply")
    assert r.returncode == 1
    assert "did not become stable" in r.stderr
    assert env.curls() == []


def test_failed_readiness_gate_fails_the_deploy(env: Env) -> None:
    r = env.run("apply", STUB_CURL_FAIL="1", KHARNESS_GATE_TRIES="2")
    assert r.returncode == 1
    assert "/api/ready failed" in r.stderr
    assert "rollback" in r.stderr
    assert len(env.curls()) == 2


def test_allow_no_provider_checks_liveness(env: Env) -> None:
    r = env.run("apply", ANTHROPIC_API_KEY="<unset>", KHARNESS_ALLOW_NO_PROVIDER="1")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["HealthCheckPath"] == "/api/health"
    assert env.stack_params()["AnthropicKey"] == "false"
    assert [c[-1] for c in env.curls()] == ["http://kh-alb-1.eu-central-1.elb.amazonaws.com/api/health"]


def test_https_with_certificate_and_domain(env: Env) -> None:
    arn = "arn:aws:acm:eu-central-1:123456789012:certificate/0f0e-11"
    r = env.run("apply", KHARNESS_CERTIFICATE_ARN=arn, KHARNESS_DOMAIN_NAME="harness.example.com")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["CertificateArn"] == arn
    (gate,) = env.curls()
    assert gate[-1] == "https://harness.example.com/api/ready"
    # checks the certificate for the domain while connecting to the load balancer (works before DNS exists)
    assert gate[gate.index("--connect-to") + 1] == "harness.example.com:443:kh-alb-1.eu-central-1.elb.amazonaws.com:443"


@pytest.mark.parametrize(("cidr", "days"), [("203.0.113.0/24", "90"), ("198.51.100.7/32", "7")])
def test_ingress_cidr_and_log_retention_reach_the_stack(env: Env, cidr: str, days: str) -> None:
    r = env.run("apply", KHARNESS_ALLOWED_CIDR=cidr, KHARNESS_LOG_RETENTION_DAYS=days)
    assert r.returncode == 0, r.stderr
    p = env.stack_params()
    assert (p["AllowedCidr"], p["LogRetentionDays"]) == (cidr, days)


def test_https_needs_no_http_opt_in(env: Env) -> None:
    arn = "arn:aws:acm:eu-central-1:123456789012:certificate/0f0e-11"
    r = env.run(
        "apply", KHARNESS_ALLOW_HTTP="<unset>", KHARNESS_CERTIFICATE_ARN=arn, KHARNESS_DOMAIN_NAME="h.example.com"
    )
    assert r.returncode == 0, r.stderr


def test_explicit_network_skips_discovery(env: Env) -> None:
    r = env.run("apply", KHARNESS_VPC_ID="vpc-0fff", KHARNESS_SUBNET_IDS="subnet-01,subnet-02")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["SubnetIds"] == "subnet-01,subnet-02"
    assert not [op for op in env.aws_ops() if op.startswith("ec2")]


def test_default_vpc_needs_two_zones(env: Env) -> None:
    env.update_state(subnets=[{"SubnetId": "subnet-0aaa", "AvailabilityZone": "eu-central-1a", "DefaultForAz": True}])
    r = env.run("apply")
    assert r.returncode == 2
    assert "fewer than two availability zones" in r.stderr


# ---------------------------------------------------------------- plan


def test_plan_prints_changes_and_changes_nothing(env: Env) -> None:
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    env.update_state(
        extra_changes=[
            {"ResourceChange": {"Action": "Remove", "LogicalResourceId": "Old", "ResourceType": "AWS::SNS::Topic"}}
        ]
    )
    before = env.get_state()
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "stack kernel-harness exists; changes on apply:" in r.stdout
    assert "DESTRUCTIVE Replace" in r.stdout and "TaskDefinition (AWS::ECS::TaskDefinition)" in r.stdout
    assert "DESTRUCTIVE Remove" in r.stdout and "Old (AWS::SNS::Topic)" in r.stdout
    assert "Modify" in r.stdout and "Service (AWS::ECS::Service)" in r.stdout
    assert f"apply deploys {REPO}@{digest(2)}" in r.stdout
    assert "SecureString /kernel-harness/ANTHROPIC_API_KEY (value not shown)" in r.stdout
    assert SECRET_KEY not in r.stdout
    after = env.get_state()
    assert after["stack"] == before["stack"] and after["params"] == before["params"]
    assert after["change_sets"] == {}  # created, printed, deleted
    ops = env.aws_ops()
    assert "cloudformation delete-change-set" in ops
    assert not [op for op in ops if op.split()[1] in ("execute-change-set", "put-parameter", "create-repository")]
    assert not [c for c in env.calls() if "docker" in c or "curl" in c]


def test_plan_for_new_stack_cleans_up_the_review_stack(env: Env) -> None:
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "does not exist; apply will create it" in r.stdout
    assert "Add" in r.stdout and "FileSystem (AWS::EFS::FileSystem)" in r.stdout
    assert "apply will push" in r.stdout
    assert env.get_state()["stack"] is None
    assert env.get_state()["repos"] == []


def test_plan_flags_state_replacement(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    env.update_state(
        extra_changes=[
            {
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "Conditional",
                    "LogicalResourceId": "FileSystem",
                    "ResourceType": "AWS::EFS::FileSystem",
                }
            }
        ]
    )
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "DESTRUCTIVE Replace (conditional)" in r.stdout
    assert "it will refuse unless KHARNESS_ALLOW_DESTRUCTIVE=1" in r.stdout


def test_plan_with_no_changes(env: Env) -> None:
    deployed(env, {"abc123": digest(2)}, current="abc123")
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "change set: no changes" in r.stdout


# ---------------------------------------------------------------- rollback


def test_rollback_to_previous_image(env: Env) -> None:
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    assert env.run("apply").returncode == 0
    r = env.run("rollback")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    # rolling back records the image it replaced, so a second rollback undoes the first
    assert st["params"]["/kernel-harness/deploy/previous-image"]["Value"] == f"{REPO}@{digest(2)}"
    assert "push" not in env.docker_ops()
    # every other parameter keeps its value
    rb = [c for c in env.calls() if "parameters" in c][-1]["parameters"]
    assert {p["ParameterKey"] for p in rb if p.get("UsePreviousValue")} >= {"VpcId", "SubnetIds", "AnthropicKey"}
    assert env.curls()[-1][-1].endswith("/api/ready")


def test_rollback_to_named_tag(env: Env) -> None:
    deployed(env, {"v1": digest(1), "v2": digest(2), "v3": digest(3)}, current="v3")
    r = env.run("rollback", "v1")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"


def test_rollback_needs_no_secrets(env: Env) -> None:
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2")
    r = env.run("rollback", "v1", KHARNESS_ADMIN_TOKEN_SHA256="<unset>", ANTHROPIC_API_KEY="<unset>")
    assert r.returncode == 0, r.stderr
    assert not [c for c in env.calls() if c.get("argv", [])[:2] == ["ssm", "put-parameter"] and "input" in c]


def test_rollback_refuses_tag_not_in_ecr(env: Env) -> None:
    deployed(env, {"v1": digest(1)}, current="v1")
    r = env.run("rollback", "nope")
    assert r.returncode == 2
    assert "not in ECR" in r.stderr
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_rollback_without_record_needs_a_tag(env: Env) -> None:
    deployed(env, {"v1": digest(1)}, current="v1")
    r = env.run("rollback")
    assert r.returncode == 2
    assert "pass a tag" in r.stderr


def test_rollback_without_stack(env: Env) -> None:
    r = env.run("rollback", "v1")
    assert r.returncode == 2
    assert "nothing to roll back" in r.stderr


# ---------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"KHARNESS_ADMIN_TOKEN_SHA256": "my-plain-token"}, "64 lower-case hex"),
        ({"KHARNESS_ADMIN_TOKEN_SHA256": "<unset>"}, "set KHARNESS_ADMIN_TOKEN_SHA256"),
        ({"ANTHROPIC_API_KEY": "<unset>"}, "no provider key set"),
        ({"AWS_REGION": "<unset>"}, "set AWS_REGION"),
        ({"STUB_AWS_VERSION": "aws-cli/1.29.0 Python/3.11"}, "aws 1.29.0 is too old"),
        ({"STUB_DOCKER_VERSION": "19.03.1"}, "docker 19.03.1 is too old"),
        ({"IMAGE_TAG": "bad tag!"}, "not a valid image tag"),
        ({"KHARNESS_STACK": "x"}, "not a valid stack name"),
        ({"KHARNESS_CERTIFICATE_ARN": "arn:aws:acm:eu-central-1:123456789012:certificate/ab"}, "KHARNESS_DOMAIN_NAME"),
        ({"KHARNESS_DOMAIN_NAME": "harness.example.com"}, "ACM certificate ARN"),
        ({"KHARNESS_CPU": "3"}, "KHARNESS_CPU must be"),
        ({"KHARNESS_ALLOW_HTTP": "<unset>"}, "KHARNESS_ALLOW_HTTP=1"),
        ({"KHARNESS_ALLOW_HTTP": "yes"}, "clear text"),
        ({"KHARNESS_ALLOWED_CIDR": "10.0.0.0"}, "KHARNESS_ALLOWED_CIDR must be"),
        ({"KHARNESS_ALLOWED_CIDR": "300.1.1.1/24"}, "KHARNESS_ALLOWED_CIDR must be"),
        ({"KHARNESS_ALLOWED_CIDR": "10.0.0.0/33"}, "KHARNESS_ALLOWED_CIDR must be"),
        ({"KHARNESS_LOG_RETENTION_DAYS": "45"}, "KHARNESS_LOG_RETENTION_DAYS must be"),
    ],
)
def test_validation_failures_stop_before_aws(env: Env, overrides: dict[str, str], message: str) -> None:
    r = env.run("apply", **overrides)
    assert r.returncode == 2, r.stdout + r.stderr
    assert message in r.stderr
    assert env.aws_ops() == []


def test_invalid_config_fails_validation(env: Env, tmp_path: Path) -> None:
    cfg = json.loads((ROOT / "deploy" / "harness.json").read_text())
    cfg["surprise"] = True
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(cfg))
    r = env.run("apply", KHARNESS_CONFIG_FILE=str(bad))
    assert r.returncode == 2
    assert "failed validation" in r.stderr
    assert env.aws_ops() == []


def test_validate_mode_touches_nothing(env: Env) -> None:
    r = env.run("validate", PATH=f"{env.bin}:{Path(sys.executable).parent}:/usr/bin:/bin")
    assert r.returncode == 0, r.stderr
    assert "validation passed" in r.stdout
    assert ("cfn-lint: " in r.stdout and "is clean" in r.stdout) or "cfn-lint not installed" in r.stdout
    assert env.aws_ops() == []


def test_validate_reports_template_lint_failures(env: Env) -> None:
    (env.bin / "cfn-lint").write_text("#!/bin/sh\necho 'E3012 bad property' >&2\nexit 2\n")
    (env.bin / "cfn-lint").chmod(0o755)
    r = env.run("validate")
    assert r.returncode == 2
    assert "cfn-lint found problems" in r.stderr


def test_unknown_mode(env: Env) -> None:
    r = env.run("destroy")
    assert r.returncode == 2
    assert "unknown mode" in r.stderr


def test_temp_dir_removed(env: Env) -> None:
    tmpdir = env.tmp / "t"
    tmpdir.mkdir()
    r = env.run("apply", TMPDIR=str(tmpdir))
    assert r.returncode == 0, r.stderr
    assert list(tmpdir.iterdir()) == []


def test_no_app_runner_left() -> None:
    for path in (
        SCRIPT,
        LIB,
        ROOT / ".github" / "workflows" / "ci.yml",
        ROOT / ".github" / "workflows" / "deploy-aws.yml",
    ):
        assert "apprunner" not in path.read_text().lower().replace(" ", ""), path


# ---------------------------------------------------------------- template


def test_template_shape() -> None:
    text = (ROOT / "deploy" / "cloudformation.yaml").read_text()
    for needle in (
        "DesiredCount: 1",
        "MaximumPercent: 100",
        "MinimumHealthyPercent: 0",
        "ContainerPath: /var/lib/kharness",
        "Value: /var/lib/kharness",
        "Default: /api/ready",
        "HealthCheckPath: !Ref HealthCheckPath",
        "LogDriver: awslogs",
        "TransitEncryption: ENABLED",
        "Encrypted: true",
        "DeletionPolicy: Retain",
        "StatusCode: HTTP_301",
        "Condition: HasCertificate",
        "Type: List<AWS::EC2::Subnet::Id>",
        "ExecutionRoleArn: !GetAtt ExecutionRole.Arn",
        "parameter/${AWS::StackName}/*",
    ):
        assert needle in text, needle
    # no account id is written into the template: only the AllowedPattern for ECR hosts mentions 12 digits

    assert not re.search(r"(?<![\[{])\b\d{12}\b", text)


@pytest.mark.skipif(shutil.which("cfn-lint") is None, reason="cfn-lint not installed")
def test_template_passes_cfn_lint() -> None:
    r = subprocess.run(
        ["cfn-lint", str(ROOT / "deploy" / "cloudformation.yaml")], capture_output=True, text=True, check=False
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- deploy_lib


def lib(*args: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LIB), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, **env},
    )


def test_deploy_lib_get_and_unknown_secret() -> None:
    assert lib("get", "Service.Missing.Deep", stdin='{"Service": {}}').stdout == "\n"
    r = lib("secret-input", "NOT_A_SECRET", os.devnull)
    assert r.returncode != 0
    assert "not a known secret" in r.stderr


def test_deploy_lib_changes_marks_destructive() -> None:
    doc = {
        "Changes": [
            {"ResourceChange": {"Action": "Add", "LogicalResourceId": "A", "ResourceType": "AWS::X::Y"}},
            {
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "False",
                    "LogicalResourceId": "B",
                    "ResourceType": "T",
                }
            },
            {
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "True",
                    "LogicalResourceId": "C",
                    "ResourceType": "T",
                }
            },
            {"ResourceChange": {"Action": "Remove", "LogicalResourceId": "D", "ResourceType": "T"}},
        ]
    }
    r = lib("changes", stdin=json.dumps(doc))
    assert r.returncode == 0
    lines = r.stdout.splitlines()
    assert [ln.strip().startswith("DESTRUCTIVE") for ln in lines] == [False, False, True, True]
    doc["Changes"].append(
        {"ResourceChange": {"Action": "Remove", "LogicalResourceId": "Logs", "ResourceType": "AWS::Logs::LogGroup"}}
    )
    assert lib("changes", stdin=json.dumps(doc)).returncode == 3


def test_deploy_lib_default_subnets() -> None:
    subnets = {
        "Subnets": [
            {"SubnetId": "subnet-2", "AvailabilityZone": "z-b", "DefaultForAz": True},
            {"SubnetId": "subnet-x", "AvailabilityZone": "z-a", "DefaultForAz": False},
            {"SubnetId": "subnet-1", "AvailabilityZone": "z-a", "DefaultForAz": True},
        ]
    }
    r = lib("default-subnets", stdin=json.dumps(subnets))
    assert (r.returncode, r.stdout.strip()) == (0, "subnet-1,subnet-2")
    assert lib("default-subnets", stdin='{"Subnets": []}').returncode == 1


def test_deploy_lib_reuse_params(tmp_path: Path) -> None:
    stacks = {
        "Stacks": [{"Parameters": [{"ParameterKey": "ImageUri", "ParameterValue": "old"}, {"ParameterKey": "VpcId"}]}]
    }
    out = tmp_path / "p.json"
    r = lib("reuse-params", str(out), stdin=json.dumps(stacks), IMAGE_REF="new@sha256:1")
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text()) == [
        {"ParameterKey": "VpcId", "UsePreviousValue": True},
        {"ParameterKey": "ImageUri", "ParameterValue": "new@sha256:1"},
    ]
    assert oct(out.stat().st_mode & 0o777) == "0o600"


# ---------------------------------------------------------------- recreate: never silently lose state

FS_OLD = "fs-0000000a"
LG = "/ecs/kernel-harness"


def failed_stack(env: Env, status: str, *, deployed_before: bool, holds_state: bool) -> None:
    """A stack in `status`; deployed_before: it once reached CREATE/UPDATE_COMPLETE; holds_state: its file system
    and log group exist (created by it, kept by DeletionPolicy Retain)."""
    resources = []
    if holds_state:
        resources = [
            {
                "LogicalResourceId": "FileSystem",
                "ResourceType": "AWS::EFS::FileSystem",
                "PhysicalResourceId": FS_OLD,
                "ResourceStatus": "DELETE_SKIPPED" if status.startswith("ROLLBACK") else "CREATE_COMPLETE",
            },
            {
                "LogicalResourceId": "LogGroup",
                "ResourceType": "AWS::Logs::LogGroup",
                "PhysicalResourceId": LG,
                "ResourceStatus": "DELETE_SKIPPED" if status.startswith("ROLLBACK") else "CREATE_COMPLETE",
            },
            {
                "LogicalResourceId": "Service",
                "ResourceType": "AWS::ECS::Service",
                "PhysicalResourceId": "svc",
                "ResourceStatus": "DELETE_FAILED",
            },
        ]
    events = ["CREATE_IN_PROGRESS"] + (["CREATE_COMPLETE", "UPDATE_COMPLETE"] if deployed_before else []) + [status]
    params = {"ImageUri": f"{REPO}@{digest(1)}"} if deployed_before else {}
    env.update_state(
        repos=["kernel-harness"],
        images={"kernel-harness": {"old1": digest(1)}},
        stack={"StackStatus": status, "Parameters": params, "resources": resources, "events": events},
        file_systems=[{"FileSystemId": FS_OLD, "Name": "kernel-harness-state"}] if holds_state else [],
        log_groups=[LG] if holds_state else [],
    )


@pytest.mark.parametrize(
    ("status", "deployed_before", "holds_state"),
    [
        ("DELETE_FAILED", True, True),
        ("DELETE_FAILED", True, False),
        ("ROLLBACK_COMPLETE", False, True),  # a failed first create that already made the (retained) state
        ("ROLLBACK_FAILED", False, True),
    ],
)
def test_recreating_a_stack_that_holds_state_is_destructive(env: Env, status, deployed_before, holds_state) -> None:
    failed_stack(env, status, deployed_before=deployed_before, holds_state=holds_state)
    plan = env.run("plan")
    assert plan.returncode == 0, plan.stderr
    assert "DESTRUCTIVE Delete and recreate stack kernel-harness" in plan.stdout
    assert "creation failed" not in plan.stdout  # not called a failed creation
    if deployed_before:
        assert "it was deployed before" in plan.stdout
    if holds_state:
        assert f"it holds state file system {FS_OLD}" in plan.stdout and f"log group {LG}" in plan.stdout
        assert f"kept: the state file system {FS_OLD} and log group {LG} are retained and reattached" in plan.stdout
    assert "apply will refuse unless KHARNESS_ALLOW_DESTRUCTIVE=1" in plan.stdout
    assert "cloudformation delete-stack" not in env.aws_ops()

    r = env.run("apply")
    assert r.returncode == 1
    assert "DESTRUCTIVE" in r.stderr and "KHARNESS_ALLOW_DESTRUCTIVE=1" in r.stderr
    assert "cloudformation delete-stack" not in env.aws_ops()
    assert "push" not in env.docker_ops()  # refused before anything was pushed or written
    assert env.get_state()["stack"]["StackStatus"] == status

    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["stack"]["StackStatus"] == "CREATE_COMPLETE"
    deletes = [c["argv"] for c in env.calls() if c.get("argv", [])[:2] == ["cloudformation", "delete-stack"]]
    assert len(deletes) == 1
    if status == "DELETE_FAILED" and holds_state:
        assert deletes[0][deletes[0].index("--retain-resources") + 1 :][:2] == ["FileSystem", "LogGroup"]
    p = env.stack_params()
    if holds_state:
        # the retained file system and log group are reattached: no new, empty file system
        assert p["ExistingFileSystemId"] == FS_OLD and p["ExistingLogGroupName"] == LG
        assert st["file_systems"] == [{"FileSystemId": FS_OLD, "Name": "kernel-harness-state"}]
        assert st["log_groups"] == [LG]
        assert f"mounts the retained state file system {FS_OLD}" in r.stdout


def test_delete_failed_stack_keeps_state_even_without_a_retain_policy(env: Env) -> None:
    """An old stack whose template had no Retain policy: --retain-resources still keeps both."""
    failed_stack(env, "DELETE_FAILED", deployed_before=True, holds_state=True)
    env.update_state(no_retain_policy=["FileSystem", "LogGroup"])
    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert [f["FileSystemId"] for f in st["file_systems"]] == [FS_OLD] and st["log_groups"] == [LG]
    assert env.stack_params()["ExistingFileSystemId"] == FS_OLD


def test_failed_first_create_without_state_is_not_destructive(env: Env) -> None:
    failed_stack(env, "ROLLBACK_COMPLETE", deployed_before=False, holds_state=False)
    plan = env.run("plan")
    assert "DESTRUCTIVE" not in plan.stdout and "holds no state" in plan.stdout
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    p = env.stack_params()
    assert p["ExistingFileSystemId"] == "" and p["ExistingLogGroupName"] == ""  # the stack makes its own


@pytest.mark.parametrize("status", ["DELETE_FAILED", "ROLLBACK_FAILED", "ROLLBACK_COMPLETE"])
@pytest.mark.parametrize("unreadable", ["events_unreadable", "resources_unreadable", "stacks_unreadable"])
def test_unreadable_history_or_resources_stop_before_any_delete(env: Env, status: str, unreadable: str) -> None:
    """When the stack's events or resources cannot be read, nothing is assumed: plan and apply stop, even with
    KHARNESS_ALLOW_DESTRUCTIVE=1, and the stack is never deleted."""
    failed_stack(env, status, deployed_before=True, holds_state=False)
    env.update_state(**{unreadable: True})
    for mode, extra in (("plan", {}), ("apply", {}), ("apply", {"KHARNESS_ALLOW_DESTRUCTIVE": "1"})):
        r = env.run(mode, **extra)
        assert r.returncode != 0, (mode, extra, r.stdout)
        assert "cannot read" in r.stderr, r.stderr
        assert "Traceback" not in r.stderr
        assert "cloudformation delete-stack" not in env.aws_ops()
    assert env.get_state()["stack"]["StackStatus"] == status
    assert "push" not in env.docker_ops()


@pytest.mark.parametrize("status", ["DELETE_FAILED", "ROLLBACK_FAILED"])
def test_a_failed_stack_that_is_not_a_failed_first_create_is_destructive(env: Env, status: str) -> None:
    """DELETE_FAILED and ROLLBACK_FAILED are never a plain failed creation: even with no deploy in the history and
    no state held, deleting them needs KHARNESS_ALLOW_DESTRUCTIVE=1."""
    failed_stack(env, status, deployed_before=False, holds_state=False)
    plan = env.run("plan")
    assert plan.returncode == 0, plan.stderr
    assert (
        "DESTRUCTIVE Delete and recreate" in plan.stdout
        and f"status {status} is not a failed first creation" in plan.stdout
    )
    r = env.run("apply")
    assert r.returncode == 1 and "DESTRUCTIVE" in r.stderr and "KHARNESS_ALLOW_DESTRUCTIVE=1" in r.stderr
    assert "cloudformation delete-stack" not in env.aws_ops()
    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 0, r.stderr
    assert "DESTRUCTIVE (allowed by KHARNESS_ALLOW_DESTRUCTIVE=1)" in r.stdout


def test_a_failed_file_system_lookup_is_reported_cleanly(env: Env) -> None:
    env.update_state(efs_unreadable=True)
    for mode in ("plan", "apply"):
        r = env.run(mode)
        assert r.returncode == 1, (mode, r.stdout)
        assert "cannot read the EFS file systems" in r.stderr
        assert "several file systems" not in r.stderr and "Traceback" not in r.stderr
        assert "cloudformation create-change-set" not in env.aws_ops()
    assert env.get_state()["stack"] is None


def test_deploy_lib_lookups_fail_closed_on_unreadable_input() -> None:
    for cmd in (
        ["retained-fs", "kernel-harness-state"],
        ["owned-state"],
        ["ever-deployed"],
        ["retained-log-group", "x"],
    ):
        for stdin in ("", "{}", "not json", '{"FileSystems": null, "StackResources": 3}'):
            r = subprocess.run(
                [sys.executable, str(LIB), *cmd], input=stdin, capture_output=True, text=True, check=False
            )
            assert r.returncode == 2, (cmd, stdin, r.stdout)
            assert "Traceback" not in r.stderr and r.stderr.startswith("deploy_lib:"), r.stderr
    several = {"FileSystems": [{"FileSystemId": f"fs-{i}", "Tags": [{"Key": "Name", "Value": "n"}]} for i in (1, 2)]}
    r = subprocess.run(
        [sys.executable, str(LIB), "retained-fs", "n"], input=json.dumps(several), capture_output=True, text=True
    )
    assert r.returncode == 1  # several: a distinct exit code from "unreadable"


def test_recreate_checks_the_retained_file_system_before_deleting_the_stack(env: Env) -> None:
    """The file system the new stack is to mount is checked before delete-stack: if it is gone, nothing is deleted."""
    failed_stack(env, "DELETE_FAILED", deployed_before=True, holds_state=True)
    env.update_state(file_systems=[])  # the state file system was deleted outside the stack
    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 2
    assert f"the retained state file system {FS_OLD} does not exist" in r.stderr
    assert "cloudformation delete-stack" not in env.aws_ops()
    assert env.get_state()["stack"]["StackStatus"] == "DELETE_FAILED"
    # with the file system present, the check runs before the delete and the recreate goes ahead
    env.update_state(file_systems=[{"FileSystemId": FS_OLD, "Name": "kernel-harness-state"}])
    r = env.run("apply", KHARNESS_ALLOW_DESTRUCTIVE="1")
    assert r.returncode == 0, r.stderr
    ops = env.aws_ops()
    delete = ops.index("cloudformation delete-stack")
    checks = [i for i, c in enumerate(env.calls()) if c.get("argv", [])[:2] == ["efs", "describe-file-systems"]]
    calls = env.calls()
    delete_call = next(i for i, c in enumerate(calls) if c.get("argv", [])[:2] == ["cloudformation", "delete-stack"])
    assert delete >= 0 and any(i < delete_call for i in checks if "--file-system-id" in calls[i]["argv"])


def test_create_reattaches_state_a_deleted_stack_left_behind(env: Env) -> None:
    env.update_state(file_systems=[{"FileSystemId": FS_OLD, "Name": "kernel-harness-state"}], log_groups=[LG])
    plan = env.run("plan")
    assert plan.returncode == 0, plan.stderr
    assert f"mounts the retained state file system {FS_OLD}" in plan.stdout
    r = env.run("apply")
    assert r.returncode == 0, r.stderr  # the retained log group name does not collide with a new one
    p = env.stack_params()
    assert p["ExistingFileSystemId"] == FS_OLD and p["ExistingLogGroupName"] == LG
    assert len(env.get_state()["file_systems"]) == 1


def test_create_refuses_two_candidate_file_systems(env: Env) -> None:
    env.update_state(
        file_systems=[
            {"FileSystemId": FS_OLD, "Name": "kernel-harness-state"},
            {"FileSystemId": "fs-0000000b", "Name": "kernel-harness-state"},
        ]
    )
    r = env.run("apply")
    assert r.returncode == 2 and "KHARNESS_EXISTING_FILE_SYSTEM_ID" in r.stderr
    r = env.run("apply", KHARNESS_EXISTING_FILE_SYSTEM_ID="fs-0000000b")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["ExistingFileSystemId"] == "fs-0000000b"


def test_create_refuses_a_missing_retained_file_system(env: Env) -> None:
    r = env.run("apply", KHARNESS_EXISTING_FILE_SYSTEM_ID="fs-0000dead")
    assert r.returncode == 2 and "does not exist" in r.stderr
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_update_keeps_the_reattached_file_system(env: Env) -> None:
    deployed(
        env,
        {"old1": digest(1), "abc123": digest(2)},
        current="old1",
        ExistingFileSystemId=FS_OLD,
        ExistingLogGroupName=LG,
    )
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    p = env.stack_params()
    assert p["ExistingFileSystemId"] == FS_OLD and p["ExistingLogGroupName"] == LG


# ---------------------------------------------------------------- digest-only deploys


def test_apply_refuses_a_non_digest_image_reference(env: Env) -> None:
    """If ECR ever reports something that is not a sha256 digest, apply must not deploy it."""
    for bad in ("latest", "sha256:abc", "sha256:" + "Z" * 64):
        env.update_state(repos=["kernel-harness"], images={"kernel-harness": {"abc123": bad}}, stack=None)
        r = env.run("apply")
        assert r.returncode == 1, (bad, r.stdout)
        assert "not a digest reference" in r.stderr
        assert "cloudformation create-change-set" not in env.aws_ops()


def test_rollback_refuses_a_tag_only_image_reference(env: Env) -> None:
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2")
    env.update_state(params={"/kernel-harness/deploy/previous-image": {"Type": "String", "Value": f"{REPO}:v1"}})
    r = env.run("rollback")
    assert r.returncode == 1 and "not a digest reference" in r.stderr
    assert "cloudformation create-change-set" not in env.aws_ops()
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"


# ---------------------------------------------------------------- deploy_lib: state helpers


def test_deploy_lib_state_helpers() -> None:
    res = {
        "StackResources": [
            {"ResourceType": "AWS::EFS::FileSystem", "PhysicalResourceId": "fs-1", "ResourceStatus": "DELETE_SKIPPED"},
            {
                "ResourceType": "AWS::Logs::LogGroup",
                "PhysicalResourceId": "/ecs/x",
                "ResourceStatus": "DELETE_COMPLETE",
            },
            {"ResourceType": "AWS::ECS::Service", "PhysicalResourceId": "s", "ResourceStatus": "CREATE_COMPLETE"},
        ]
    }
    assert lib("owned-state", stdin=json.dumps(res)).stdout == "FileSystem fs-1\n"
    ev = {"StackEvents": [{"ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "ROLLBACK_COMPLETE"}]}
    assert lib("ever-deployed", stdin=json.dumps(ev)).returncode == 1
    ev["StackEvents"].append({"ResourceType": "AWS::ECS::Service", "ResourceStatus": "CREATE_COMPLETE"})
    assert lib("ever-deployed", stdin=json.dumps(ev)).returncode == 1  # a resource's event is not the stack's
    ev["StackEvents"].append({"ResourceType": "AWS::CloudFormation::Stack", "ResourceStatus": "UPDATE_COMPLETE"})
    assert lib("ever-deployed", stdin=json.dumps(ev)).returncode == 0
    fs = {
        "FileSystems": [
            {"FileSystemId": "fs-1", "LifeCycleState": "available", "Tags": [{"Key": "Name", "Value": "k-state"}]}
        ]
    }
    assert lib("retained-fs", "k-state", stdin=json.dumps(fs)).stdout.strip() == "fs-1"
    assert lib("retained-fs", "other", stdin=json.dumps(fs)).stdout.strip() == ""
    fs["FileSystems"].append({"FileSystemId": "fs-2", "Tags": [{"Key": "Name", "Value": "k-state"}]})
    assert lib("retained-fs", "k-state", stdin=json.dumps(fs)).returncode == 1
    groups = {"logGroups": [{"logGroupName": "/ecs/k-2"}, {"logGroupName": "/ecs/k"}]}
    assert lib("retained-log-group", "/ecs/k", stdin=json.dumps(groups)).stdout.strip() == "/ecs/k"
    assert lib("retained-log-group", "/ecs/q", stdin=json.dumps(groups)).stdout.strip() == ""
    add_fs = {
        "Changes": [
            {
                "ResourceChange": {
                    "Action": "Add",
                    "LogicalResourceId": "FileSystem",
                    "ResourceType": "AWS::EFS::FileSystem",
                }
            }
        ]
    }
    assert lib("changes", stdin=json.dumps(add_fs)).returncode == 0  # a create adds its file system
    r = lib("changes", "--update", stdin=json.dumps(add_fs))
    assert r.returncode == 3 and "DESTRUCTIVE" in r.stdout and "empty state file system" in r.stdout


def _resource_block(text: str, name: str) -> str:

    m = re.search(rf"^  {name}:\n(.*?)(?=^  [A-Za-z]+:\n|^[A-Za-z]+:)", text, re.MULTILINE | re.DOTALL)
    assert m, name
    return m.group(1)


def test_template_retains_and_reattaches_state() -> None:
    text = (ROOT / "deploy" / "cloudformation.yaml").read_text()
    resources = text[text.index("\nResources:\n") : text.index("\nOutputs:\n")]
    for name in ("FileSystem", "LogGroup"):
        block = _resource_block(resources + "\nX:\n", name)
        assert "DeletionPolicy: Retain" in block and "UpdateReplacePolicy: Retain" in block, name
    assert "Condition: CreateFileSystem" in _resource_block(resources + "\nX:\n", "FileSystem")
    assert "Condition: CreateLogGroup" in _resource_block(resources + "\nX:\n", "LogGroup")
    for p in ("ExistingFileSystemId:", "ExistingLogGroupName:"):
        assert f"\n  {p}" in text
    assert "!If [CreateFileSystem, !Ref FileSystem, !Ref ExistingFileSystemId]" in text
    assert "!If [CreateLogGroup, !Ref LogGroup, !Ref ExistingLogGroupName]" in text
    assert "!Ref FileSystem\n" not in text and "!Ref LogGroup\n" not in text  # every use goes through the !If


# ---------------------------------------------------------------- CI runs are confirmed by GitHub, not by env vars


def _nothing_recorded_or_deployed(env: Env) -> None:
    st = env.get_state()
    assert not [k for k in st["params"] if "/deploy/verified/" in k]
    assert "push" not in env.docker_ops() and "load" not in env.docker_ops()
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_fake_ci_environment_outside_ci_cannot_record_a_local_image(env: Env) -> None:
    """GITHUB_ACTIONS=true and an invented GITHUB_RUN_ID on a workstation: GitHub knows no such run, so the local
    archive is neither pushed nor recorded as verified, and nothing is deployed."""
    r = env.run("apply", GITHUB_ACTIONS="true", GITHUB_RUN_ID="987654321")
    assert r.returncode == 1
    assert "cannot read https://api.github.com/repos/" in r.stderr and "not trusted" in r.stderr
    _nothing_recorded_or_deployed(env)
    assert env.get_state()["stack"] is None


@pytest.mark.parametrize(
    ("run", "message"),
    [
        ({"repo": "someone/fork"}, "belongs to someone/fork"),
        ({"head_repo": "someone/fork"}, "built code from someone/fork"),
        ({"event": "pull_request"}, "not by a push or a manual dispatch"),
        ({"sha": "0" * 40}, "is for commit"),
        ({"conclusion": "failure"}, "concluded failure"),
        ({"conclusion": "cancelled"}, "concluded cancelled"),
        ({"job_conclusion": "failure"}, "the image job of run 4242 concluded 'failure'"),
        ({"job_name": "checks / test-image"}, "has no single image job"),
        ({"annotated": "sha256:" + "d" * 64}, "verified sha256:" + "d" * 64),
    ],
)
def test_a_ci_run_github_does_not_confirm_is_refused(env: Env, run: dict[str, Any], message: str) -> None:
    sha = run.pop("sha", HEAD_SHA)
    env.update_state(github=ci_run(CI_RUN, ARCHIVE_ID, sha, **run))
    r = env.run("apply")
    assert r.returncode != 0
    assert message in r.stderr, r.stderr
    assert "no single image job" in r.stderr or "GitHub does not confirm" in r.stderr
    _nothing_recorded_or_deployed(env)


def test_the_run_must_be_for_the_checked_out_commit(env: Env) -> None:
    r = env.run("apply", GITHUB_SHA="1" * 40)
    assert r.returncode == 2 and f"this checkout is at {HEAD_SHA}, not {'1' * 40}" in r.stderr
    _nothing_recorded_or_deployed(env)


def _tree_copy(dest: Path) -> Path:
    """The files deploy_aws.sh reads from its checkout, copied to `dest` without the .git directory."""
    for name in ("scripts", "deploy", "kharness"):
        shutil.copytree(ROOT / name, dest / name, ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "Dockerfile"):
        shutil.copy(ROOT / name, dest / name)
    (dest / "example").symlink_to(ROOT / "example")  # the config's data_dir, read only
    return dest / "scripts" / "deploy_aws.sh"


def _git(cwd: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd), "GIT_CONFIG_NOSYSTEM": "1"}
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    out = subprocess.run(["git", *ident, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def test_a_checkout_at_another_commit_than_the_ci_run_is_refused(env: Env, tmp_path: Path) -> None:
    """The CI run is for HEAD_SHA, but the deploy script, template and config come from a checkout at another commit."""
    tree = tmp_path / "other"
    tree.mkdir()
    script = _tree_copy(tree)
    _git(tree, "init", "-q")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "another commit")
    other = _git(tree, "rev-parse", "HEAD")
    assert other != HEAD_SHA
    # GITHUB_SHA names the run's commit: the checkout is not at it
    r = env.run("apply", script=script)
    assert r.returncode == 2 and f"this checkout is at {other}, not {HEAD_SHA}" in r.stderr, r.stderr
    _nothing_recorded_or_deployed(env)
    # GITHUB_SHA set to the checkout's commit: GitHub says the run is for HEAD_SHA, so it is still refused
    r = env.run("apply", script=script, GITHUB_SHA=other)
    assert r.returncode == 1 and f"is for commit '{HEAD_SHA}', not '{other}'" in r.stderr, r.stderr
    _nothing_recorded_or_deployed(env)
    assert env.get_state()["stack"] is None


def test_a_tree_that_is_not_a_git_checkout_is_refused(env: Env, tmp_path: Path) -> None:
    """No .git: the commit check fails closed (it is never skipped), also inside the CI run that verified the image."""
    tree = tmp_path / "plain"
    tree.mkdir()
    script = _tree_copy(tree)
    r = env.run("apply", script=script)
    assert r.returncode == 2 and "is not a git checkout" in r.stderr, r.stderr
    _nothing_recorded_or_deployed(env)
    assert not env.github_reads()  # refused before any CI run is even asked about
    # a copy that sits inside some other repository is not a checkout of its own either
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-q")
    (outer / "README").write_text("x")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-q", "-m", "outer")
    (outer / "tree").mkdir()
    script = _tree_copy(outer / "tree")
    r = env.run("apply", script=script, GITHUB_SHA=_git(outer, "rev-parse", "HEAD"))
    assert r.returncode == 2 and "is not a git checkout" in r.stderr, r.stderr
    _nothing_recorded_or_deployed(env)
    assert env.get_state()["stack"] is None


@pytest.mark.parametrize(
    "conclusion", ["neutral", "skipped", "action_required", "stale", "timed_out", "startup_failure", "whatever"]
)
def test_a_run_that_did_not_conclude_success_is_refused(env: Env, conclusion: str) -> None:
    env.update_state(github=ci_run(CI_RUN, ARCHIVE_ID, conclusion=conclusion))
    r = env.run("apply")
    assert r.returncode == 1 and f"run {CI_RUN} concluded" in r.stderr and conclusion in r.stderr, r.stderr
    assert "GitHub does not confirm" in r.stderr
    _nothing_recorded_or_deployed(env)
    # the same run named by a verified record (a tag deploy or a rollback) is refused too
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2")
    st = env.get_state()
    for key, value in ci_run(5000, "sha256:" + "1" * 64, conclusion=conclusion).items():
        if key.endswith("/runs/5000"):
            st["github"][key] = value
    env.set_state(st)
    r = env.run("rollback", "v1")
    assert r.returncode == 1 and "run 5000 concluded" in r.stderr, r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"


def test_only_the_run_this_deploy_belongs_to_may_still_be_in_progress(env: Env) -> None:
    """An unconcluded run is accepted only as the run this deploy job is part of (GITHUB_RUN_ID inside Actions)."""
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2")
    st = env.get_state()
    run = st["github"][f"repos/{SLUG}/actions/runs/5000"]
    st["github"][f"repos/{SLUG}/actions/runs/5000"] = {**run, "status": "in_progress", "conclusion": None}
    env.set_state(st)
    # another run (this deploy is run 4242): not concluded, so not success
    r = env.run("rollback", "v1")
    assert r.returncode == 1 and "run 5000 has not concluded success" in r.stderr, r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(2)}"
    # outside Actions, GITHUB_RUN_ID alone does not make a run "this one"
    r = env.run("rollback", "v1", GITHUB_RUN_ID="5000", GITHUB_ACTIONS="<unset>")
    assert r.returncode == 1 and "run 5000 has not concluded success" in r.stderr, r.stderr
    # inside the run itself, still in progress, it is accepted (its image job succeeded and annotated the image)
    r = env.run("rollback", "v1", GITHUB_RUN_ID="5000")
    assert r.returncode == 0, r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    # a completed run without a conclusion is never accepted, not even as the current run
    st = env.get_state()
    st["github"][f"repos/{SLUG}/actions/runs/5001"] = {
        **st["github"][f"repos/{SLUG}/actions/runs/5001"],
        "status": "completed",
        "conclusion": None,
    }
    env.set_state(st)
    r = env.run("rollback", "v2", GITHUB_RUN_ID="5001")
    assert r.returncode == 1 and "run 5001 has not concluded success" in r.stderr, r.stderr


def test_without_a_token_or_with_github_unreachable_nothing_is_trusted(env: Env) -> None:
    r = env.run("apply", GITHUB_TOKEN="<unset>")
    assert r.returncode == 2 and "set GITHUB_TOKEN" in r.stderr
    _nothing_recorded_or_deployed(env)
    env.update_state(github_unreachable=True)
    r = env.run("apply")
    assert r.returncode == 1 and "cannot read https://api.github.com/" in r.stderr
    _nothing_recorded_or_deployed(env)


def test_a_run_of_another_repository_than_the_committed_one_is_refused(env: Env) -> None:
    r = env.run("apply", GITHUB_REPOSITORY="someone/fork")
    assert r.returncode == 2 and f"only images verified by CI runs of {SLUG}" in r.stderr
    _nothing_recorded_or_deployed(env)


def test_the_github_token_is_never_on_a_command_line(env: Env) -> None:
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    reads = env.github_reads()
    assert f"https://api.github.com/repos/{SLUG}/actions/runs/{CI_RUN}" in reads
    assert f"https://api.github.com/repos/{SLUG}/check-runs/{CI_RUN * 10}/annotations?per_page=100" in reads
    for c in env.calls():
        assert GH_TOKEN not in json.dumps(c)


def test_a_forged_record_is_not_deployed(env: Env) -> None:
    """A record written by hand (or by an earlier, env-trusting version) names a run GitHub does not confirm."""
    deployed(env, {"old1": digest(1), "abc123": digest(2)}, current="old1")
    no_archive = {"KHARNESS_IMAGE_ARCHIVE": "<unset>", "KHARNESS_EXPECT_IMAGE_ID": "<unset>"}
    st = env.get_state()
    st["params"][verified_record(digest(2))]["Value"] = record_of(ARCHIVE_ID, 31337)  # no such run
    env.set_state(st)
    r = env.run("apply", **no_archive)
    assert r.returncode == 1 and "not trusted" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    # a record naming a run of another repository
    st["params"][verified_record(digest(2))]["Value"] = (
        f"image={ARCHIVE_ID} run=https://github.com/someone/fork/actions/runs/{CI_RUN} commit={HEAD_SHA}"
    )
    env.set_state(st)
    r = env.run("apply", **no_archive)
    assert r.returncode == 1 and f"names no CI run of {SLUG}" in r.stderr
    # a real run that verified another image than the one ECR holds under the digest
    st["params"][verified_record(digest(2))]["Value"] = record_of("sha256:" + "9" * 64, CI_RUN)
    st["github"].update(ci_run(CI_RUN, "sha256:" + "9" * 64))
    env.set_state(st)
    r = env.run("apply", **no_archive)
    assert r.returncode == 1 and "ECR holds image" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}"
    assert "cloudformation create-change-set" not in env.aws_ops()


def test_rollback_re_verifies_the_ci_run(env: Env) -> None:
    deployed(env, {"v1": digest(1), "v2": digest(2)}, current="v2")
    st = env.get_state()
    st["github"] = {}  # GitHub confirms no run at all
    env.set_state(st)
    r = env.run("rollback", "v1")
    assert r.returncode == 1 and "not trusted" in r.stderr
    assert env.stack_params()["ImageUri"] == f"{REPO}@{digest(1)}".replace(digest(1), digest(2))
    r = env.run("rollback", "v1", GITHUB_TOKEN="<unset>")
    assert r.returncode == 2 and "set GITHUB_TOKEN" in r.stderr


def test_plan_outside_ci_says_apply_needs_a_ci_verified_tag(env: Env) -> None:
    deployed(env, {"old1": digest(1)}, current="old1")
    outside = {
        "KHARNESS_IMAGE_ARCHIVE": "<unset>",
        "KHARNESS_EXPECT_IMAGE_ID": "<unset>",
        "GITHUB_ACTIONS": "<unset>",
        "GITHUB_RUN_ID": "<unset>",
        "GITHUB_TOKEN": "<unset>",
    }
    r = env.run("plan", **outside)
    assert r.returncode == 0, r.stderr
    assert "apply will push" not in r.stdout
    assert "apply deploys only a CI-verified tag, so here it would refuse" in r.stdout
    # and apply does refuse, as plan said
    r = env.run("apply", **outside)
    assert r.returncode == 2 and "apply deploys only an image a CI run verified" in r.stderr
    # inside the CI run that holds the verified archive, plan says apply pushes it once GitHub confirms the run
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert f"apply will push this run's image archive as {REPO}:abc123" in r.stdout
    assert f"once the GitHub API confirms that CI run {CI_RUN} verified that image" in r.stdout


def test_the_default_image_tag_is_the_first_12_characters_of_the_commit(env: Env) -> None:
    """Without IMAGE_TAG the ECR tag is the checkout's commit, cut to 12 characters."""
    r = env.run("apply", IMAGE_TAG="<unset>")
    assert r.returncode == 0, r.stderr
    tags = env.get_state()["images"]["kernel-harness"]
    assert list(tags) == [HEAD_SHA[:12]] and len(HEAD_SHA[:12]) == 12
    tagged = [c["docker"] for c in env.calls() if "docker" in c and c["docker"][0] == "tag"]
    assert tagged and tagged[0][-1] == f"{REPO}:{HEAD_SHA[:12]}"
    # an empty IMAGE_TAG is no tag either: the same default, now the tag apply pushed
    r = env.run("plan", IMAGE_TAG="")
    assert r.returncode == 0, r.stderr
    assert f"image tag {HEAD_SHA[:12]} is already in ECR and on the verified record" in r.stdout, r.stdout


def test_deploy_lib_run_checks() -> None:
    answers = ci_run(CI_RUN, ARCHIVE_ID)
    run = answers[f"repos/{SLUG}/actions/runs/{CI_RUN}"]
    jobs = answers[f"repos/{SLUG}/actions/runs/{CI_RUN}/jobs?per_page=100"]
    notes = answers[f"repos/{SLUG}/check-runs/{CI_RUN * 10}/annotations?per_page=100"]
    # the run is still in progress: accepted only as the run this deploy is a job of
    ok = deploy_lib.run_problems(run, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID, current_run=True)
    assert ok == []
    assert deploy_lib.run_problems(run, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID) == [
        f"run {CI_RUN} has not concluded success (it is not the run this deploy is a job of)"
    ]
    done = {**run, "status": "completed", "conclusion": "success"}
    assert deploy_lib.run_problems(done, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID) == []
    for conclusion in ("neutral", "skipped", "action_required", "failure", "cancelled", "", "SUCCESS"):
        bad = {**done, "conclusion": conclusion}
        for current in (False, True):
            assert deploy_lib.run_problems(
                bad, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID, current_run=current
            ), conclusion
    # success that GitHub does not report as completed is not success yet
    assert deploy_lib.run_problems(
        {**done, "status": "in_progress"}, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID
    )
    assert deploy_lib.run_problems(
        {**run, "status": "completed"}, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID, current_run=True
    )
    assert deploy_lib.run_problems(run, jobs, notes, SLUG, "1", HEAD_SHA, ARCHIVE_ID)  # another run id
    assert deploy_lib.run_problems(run, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, "sha256:" + "b" * 64)
    assert deploy_lib.run_problems(run, jobs, [], SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID)  # no annotation
    two = [*notes, {"title": "kharness-verified-image", "message": "sha256:" + "b" * 64, "annotation_level": "notice"}]
    assert deploy_lib.run_problems(run, jobs, two, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID)  # ambiguous
    warn = [{**notes[0], "annotation_level": "warning"}]
    assert deploy_lib.run_problems(run, jobs, warn, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID)
    assert deploy_lib.run_problems(None, jobs, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID)
    assert deploy_lib.run_problems(run, {}, notes, SLUG, str(CI_RUN), HEAD_SHA, ARCHIVE_ID)
    # the annotation checks on a run that passes everything else (concluded success, or the deploy's own run still
    # in progress): each refusal is then the only problem, so no other check can mask it
    other = "sha256:" + "b" * 64
    for passing, current in ((done, False), (run, True)):

        def problems(annotations: Any, image_id: str = ARCHIVE_ID, r: Any = passing, c: bool = current) -> Any:
            return deploy_lib.run_problems(r, jobs, annotations, SLUG, str(CI_RUN), HEAD_SHA, image_id, current_run=c)

        assert problems(notes) == []
        # only a notice-level annotation counts: the same annotation as a warning (or an error) vouches for nothing
        for level in ("warning", "failure", "error", None):
            assert problems([{**notes[0], "annotation_level": level}, notes[1]]) == [
                f"the image job of run {CI_RUN} verified no image, not {ARCHIVE_ID}"
            ], level
        # a run that annotated more than one image is ambiguous, even when one of them is this image
        assert problems(two) == [f"the image job of run {CI_RUN} verified {ARCHIVE_ID}, {other}, not {ARCHIVE_ID}"]
        assert problems([]) == [f"the image job of run {CI_RUN} verified no image, not {ARCHIVE_ID}"]
        assert problems(notes, other) == [f"the image job of run {CI_RUN} verified {ARCHIVE_ID}, not {other}"]
        assert problems({"message": "not a list"}) == ["the GitHub API returned no annotation list for the image job"]
    assert deploy_lib.image_job({"jobs": [{"id": 1, "name": "image"}]}) == {"id": 1, "name": "image"}
    assert deploy_lib.image_job({"jobs": [{"id": 1, "name": "image"}, {"id": 2, "name": "x / image"}]}) is None
    rec = record_of(ARCHIVE_ID, CI_RUN)
    assert deploy_lib.parse_record(rec)["image"] == ARCHIVE_ID
    assert deploy_lib.record_run_id(rec, SLUG) == str(CI_RUN)
    with pytest.raises(deploy_lib.Unreadable):
        deploy_lib.record_run_id("image=x run=y commit=z", SLUG)
    with pytest.raises(deploy_lib.Unreadable):
        deploy_lib.repo_slug('[project]\nname = "x"\n')
    assert deploy_lib.repo_slug('[project.urls]\nRepository = "https://github.com/a/b.git"\n') == "a/b"
