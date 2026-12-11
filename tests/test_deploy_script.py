"""scripts/deploy_aws.sh against stubbed aws, docker and curl (tests/stubs) on PATH."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deploy_aws.sh"
STUBS = ROOT / "tests" / "stubs"
TOKEN_HASH = hashlib.sha256(b"deploy-test").hexdigest()
SECRET_KEY = "sk-test-not-a-real-key-9f8e7d"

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
        self.set_state({"repos": [], "images": {}, "roles": [], "params": {}, "service": None})

    def set_state(self, st: dict[str, Any]) -> None:
        self.state.write_text(json.dumps(st))

    def get_state(self) -> dict[str, Any]:
        return json.loads(self.state.read_text())

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines() if line]

    def aws_ops(self) -> list[str]:
        return [" ".join(c["argv"][:2]) for c in self.calls() if "argv" in c and c["argv"] != ["--version"]]

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        base = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.tmp),
            "STUB_STATE": str(self.state),
            "STUB_LOG": str(self.log),
            "AWS_REGION": "eu-central-1",
            "KHARNESS_ADMIN_TOKEN_SHA256": TOKEN_HASH,
            "ANTHROPIC_API_KEY": SECRET_KEY,
            "IMAGE_TAG": "abc123",
            "KHARNESS_POLL_SECONDS": "0",
            "KHARNESS_IAM_SETTLE_SECONDS": "0",
            "KHARNESS_STATE_DIR": str(self.tmp / "kstate"),
        }
        base.update(env)
        base = {k: v for k, v in base.items() if v != "<unset>"}
        return subprocess.run(
            ["bash", str(SCRIPT), *args], env=base, capture_output=True, text=True, timeout=120, check=False
        )


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def deployed_state(tags: list[str], current: str) -> dict[str, Any]:
    image = f"123456789012.dkr.ecr.eu-central-1.amazonaws.com/kernel-harness:{current}"
    return {
        "repos": ["kernel-harness"],
        "images": {"kernel-harness": tags},
        "roles": ["kernel-harness-ecr-access", "kernel-harness-instance"],
        "params": {},
        "service": {
            "ServiceName": "kernel-harness",
            "ServiceArn": "arn:aws:apprunner:eu-central-1:123456789012:service/kernel-harness/abc",
            "ServiceUrl": "abc.awsapprunner.com",
            "Status": "RUNNING",
            "busy": 0,
            "SourceConfiguration": {
                "AutoDeploymentsEnabled": False,
                "AuthenticationConfiguration": {
                    "AccessRoleArn": "arn:aws:iam::123456789012:role/kernel-harness-ecr-access"
                },
                "ImageRepository": {
                    "ImageIdentifier": image,
                    "ImageRepositoryType": "ECR",
                    "ImageConfiguration": {
                        "Port": "8080",
                        "RuntimeEnvironmentVariables": {"KHARNESS_CONFIG": "/app/deploy/harness.json"},
                        "RuntimeEnvironmentSecrets": {},
                    },
                },
            },
            "InstanceConfiguration": {
                "Cpu": "1 vCPU",
                "Memory": "2 GB",
                "InstanceRoleArn": "arn:aws:iam::123456789012:role/kernel-harness-instance",
            },
            "HealthCheckConfiguration": {"Protocol": "HTTP", "Path": "/api/health"},
        },
    }


def test_create_from_nothing(env: Env) -> None:
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["repos"] == ["kernel-harness"]
    assert st["images"]["kernel-harness"] == ["abc123"]
    assert sorted(st["roles"]) == ["kernel-harness-ecr-access", "kernel-harness-instance"]
    svc = st["service"]
    assert svc["Status"] == "RUNNING"
    img = svc["SourceConfiguration"]["ImageRepository"]
    assert img["ImageIdentifier"].endswith("/kernel-harness:abc123")
    secrets = img["ImageConfiguration"]["RuntimeEnvironmentSecrets"]
    assert set(secrets) == {"KHARNESS_ADMIN_TOKEN_SHA256", "ANTHROPIC_API_KEY"}
    assert all(
        v.startswith("arn:aws:ssm:eu-central-1:123456789012:parameter/kernel-harness/") for v in secrets.values()
    )
    assert st["params"]["/kernel-harness/ANTHROPIC_API_KEY"] == {"Type": "SecureString", "Value": SECRET_KEY}
    builds = [c["docker"] for c in env.calls() if "docker" in c and c["docker"][0] == "build"]
    assert len(builds) == 1
    assert "--provenance=false" in builds[0]
    assert any(a.startswith("SOURCE_DATE_EPOCH=") for a in builds[0])
    # the post-deploy gate checks readiness, not just liveness
    urls = [c["curl"][-1] for c in env.calls() if "curl" in c]
    assert urls == ["https://abc.awsapprunner.com/api/ready"]
    assert "create-service" in " ".join(env.aws_ops())
    assert "no previous" not in r.stdout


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
    assert all(p["input_mode"] == "0o600" for p in puts)
    assert SECRET_KEY not in r.stdout + r.stderr


def test_update_records_previous_image_and_reuses_existing_tag(env: Env) -> None:
    env.set_state(deployed_state(["old1", "abc123"], current="old1"))
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["service"]["SourceConfiguration"]["ImageRepository"]["ImageIdentifier"].endswith(":abc123")
    assert st["params"]["/kernel-harness/deploy/previous-image"]["Value"].endswith(":old1")
    # tag already in ECR: no build, no push
    assert not [c for c in env.calls() if "docker" in c and c["docker"][0] in ("build", "push")]
    assert "update-service" in " ".join(env.aws_ops())
    assert "create-service" not in " ".join(env.aws_ops())


def test_apply_twice_is_idempotent(env: Env) -> None:
    assert env.run("apply").returncode == 0
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["images"]["kernel-harness"] == ["abc123"]  # pushed once
    assert sorted(st["roles"]) == ["kernel-harness-ecr-access", "kernel-harness-instance"]
    assert "/kernel-harness/deploy/previous-image" not in st["params"]  # same image: nothing to roll back to


def test_waits_for_operation_in_progress_before_update(env: Env) -> None:
    st = deployed_state(["old1"], current="old1")
    st["service"].update(Status="OPERATION_IN_PROGRESS", busy=3)
    env.set_state(st)
    r = env.run("apply")
    assert r.returncode == 0, r.stderr  # the stub refuses update-service unless RUNNING


def test_create_failed_service_is_recreated(env: Env) -> None:
    st = deployed_state(["old1"], current="old1")
    st["service"]["Status"] = "CREATE_FAILED"
    env.set_state(st)
    r = env.run("apply")
    assert r.returncode == 0, r.stderr
    ops = env.aws_ops()
    assert ops.index("apprunner delete-service") < ops.index("apprunner create-service")
    assert env.get_state()["service"]["Status"] == "RUNNING"


def test_plan_prints_diff_and_changes_nothing(env: Env) -> None:
    env.set_state(deployed_state(["old1"], current="old1"))
    before = env.get_state()
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "--- current" in r.stdout and "+++ desired" in r.stdout
    assert '-  "Image": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/kernel-harness:old1"' in r.stdout
    assert '+  "Image": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/kernel-harness:abc123"' in r.stdout
    assert "apply will build and push" in r.stdout
    assert "SecureString /kernel-harness/ANTHROPIC_API_KEY (value not shown)" in r.stdout
    assert SECRET_KEY not in r.stdout
    assert env.get_state() == before
    mutating = ("create", "update", "put", "delete", "attach")
    assert not [op for op in env.aws_ops() if op.split()[1].startswith(mutating)]
    assert not [c for c in env.calls() if "docker" in c or "curl" in c]


def test_plan_for_new_service(env: Env) -> None:
    r = env.run("plan")
    assert r.returncode == 0, r.stderr
    assert "does not exist; apply will create it" in r.stdout
    assert "(to be created)" in r.stdout
    assert env.get_state()["service"] is None


def test_rollback_to_previous_image(env: Env) -> None:
    env.set_state(deployed_state(["old1", "abc123"], current="old1"))
    assert env.run("apply").returncode == 0
    r = env.run("rollback")
    assert r.returncode == 0, r.stderr
    st = env.get_state()
    assert st["service"]["SourceConfiguration"]["ImageRepository"]["ImageIdentifier"].endswith(":old1")
    # rolling back records the image it replaced, so a second rollback undoes the first
    assert st["params"]["/kernel-harness/deploy/previous-image"]["Value"].endswith(":abc123")
    assert not [c for c in env.calls() if "docker" in c and c["docker"][0] in ("build", "push")]


def test_rollback_to_named_tag(env: Env) -> None:
    env.set_state(deployed_state(["v1", "v2", "v3"], current="v3"))
    r = env.run("rollback", "v1")
    assert r.returncode == 0, r.stderr
    img = env.get_state()["service"]["SourceConfiguration"]["ImageRepository"]["ImageIdentifier"]
    assert img.endswith(":v1")


def test_rollback_refuses_tag_not_in_ecr(env: Env) -> None:
    env.set_state(deployed_state(["v1"], current="v1"))
    r = env.run("rollback", "nope")
    assert r.returncode == 2
    assert "not in ECR" in r.stderr
    assert "apprunner update-service" not in env.aws_ops()


def test_rollback_without_record_needs_a_tag(env: Env) -> None:
    env.set_state(deployed_state(["v1"], current="v1"))
    r = env.run("rollback")
    assert r.returncode == 2
    assert "pass a tag" in r.stderr


def test_failed_readiness_gate_fails_the_deploy(env: Env) -> None:
    r = env.run("apply", STUB_CURL_FAIL="1", KHARNESS_GATE_TRIES="2")
    assert r.returncode == 1
    assert "/api/ready failed" in r.stderr
    assert "rollback" in r.stderr


def test_allow_no_provider_gates_on_health(env: Env) -> None:
    r = env.run("apply", ANTHROPIC_API_KEY="<unset>", KHARNESS_ALLOW_NO_PROVIDER="1")
    assert r.returncode == 0, r.stderr
    urls = [c["curl"][-1] for c in env.calls() if "curl" in c]
    assert urls == ["https://abc.awsapprunner.com/api/health"]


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
        ({"KHARNESS_SERVICE": "x"}, "not a valid App Runner service name"),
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
    r = env.run("validate")
    assert r.returncode == 0, r.stderr
    assert "validation passed" in r.stdout
    assert env.aws_ops() == []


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


def test_deploy_lib_get_handles_missing_paths() -> None:
    lib = ROOT / "scripts" / "deploy_lib.py"
    r = subprocess.run(
        [sys.executable, str(lib), "get", "Service.Missing.Deep"],
        input='{"Service": {}}',
        capture_output=True,
        text=True,
        check=True,
    )
    assert r.stdout == "\n"
    r = subprocess.run(
        [sys.executable, str(lib), "secret-input", "NOT_A_SECRET", os.devnull],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode != 0
    assert "not a known secret" in r.stderr
