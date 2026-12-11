"""JSON helpers for scripts/deploy_aws.sh.

The shell script calls this instead of `aws ... --query` and hand-built JSON strings, so that
quoting is never an issue and secret values are only ever read from the environment and written
to private files, never put on a command line.

Subcommands:
  get PATH                 read JSON on stdin, print the value at a dotted PATH ("" when absent)
  find-service NAME        read `apprunner list-services` JSON on stdin, print the ARN or ""
  image-tags               read `ecr describe-images` JSON on stdin, print one tag per line
  desired                  print the desired App Runner service config (from environment vars)
  current                  read `apprunner describe-service` JSON on stdin, print it in the same shape
  diff A B                 print a unified diff of two JSON files; exit 0 always
  service-input OP WANT OUT  write --cli-input-json for create-service/update-service (OP) from WANT to OUT
  secret-input NAME FILE   write --cli-input-json for `ssm put-parameter` of env var NAME to FILE (0600)
"""

from __future__ import annotations

import difflib
import json
import os
import sys
from pathlib import Path
from typing import Any

SECRET_NAMES = ("KHARNESS_ADMIN_TOKEN_SHA256", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"deploy_lib: {name} is not set")
    return value


def _dig(doc: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(doc, list):
            try:
                doc = doc[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(doc, dict):
            doc = doc.get(part)
        else:
            return None
    return doc


def desired() -> dict[str, Any]:
    service, region, account = _env("SERVICE"), _env("REGION"), _env("ACCOUNT")
    secrets = {
        name: f"arn:aws:ssm:{region}:{account}:parameter/{service}/{name}"
        for name in SECRET_NAMES
        if os.environ.get(name)
    }
    return {
        "ServiceName": service,
        "Image": _env("IMAGE"),
        "Port": "8080",
        "AccessRoleArn": _env("ACCESS_ROLE_ARN"),
        "InstanceRoleArn": _env("INSTANCE_ROLE_ARN"),
        "Cpu": _env("CPU"),
        "Memory": _env("MEMORY"),
        "RuntimeEnvironmentVariables": {"KHARNESS_CONFIG": _env("CONFIG_IN_IMAGE")},
        "RuntimeEnvironmentSecrets": secrets,
        "HealthCheck": {
            "Protocol": "HTTP",
            "Path": "/api/health",
            "Interval": 10,
            "Timeout": 5,
            "HealthyThreshold": 1,
            "UnhealthyThreshold": 5,
        },
        "AutoDeploymentsEnabled": False,
    }


def current(described: dict[str, Any]) -> dict[str, Any]:
    svc = described.get("Service") or {}
    src = svc.get("SourceConfiguration") or {}
    repo = src.get("ImageRepository") or {}
    img = repo.get("ImageConfiguration") or {}
    inst = svc.get("InstanceConfiguration") or {}
    return {
        "ServiceName": svc.get("ServiceName"),
        "Image": repo.get("ImageIdentifier"),
        "Port": img.get("Port"),
        "AccessRoleArn": (src.get("AuthenticationConfiguration") or {}).get("AccessRoleArn"),
        "InstanceRoleArn": inst.get("InstanceRoleArn"),
        "Cpu": inst.get("Cpu"),
        "Memory": inst.get("Memory"),
        "RuntimeEnvironmentVariables": img.get("RuntimeEnvironmentVariables") or {},
        "RuntimeEnvironmentSecrets": img.get("RuntimeEnvironmentSecrets") or {},
        "HealthCheck": svc.get("HealthCheckConfiguration") or {},
        "AutoDeploymentsEnabled": src.get("AutoDeploymentsEnabled"),
    }


def service_input(op: str, want: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "SourceConfiguration": {
            "AuthenticationConfiguration": {"AccessRoleArn": want["AccessRoleArn"]},
            "AutoDeploymentsEnabled": want["AutoDeploymentsEnabled"],
            "ImageRepository": {
                "ImageIdentifier": want["Image"],
                "ImageRepositoryType": "ECR",
                "ImageConfiguration": {
                    "Port": want["Port"],
                    "RuntimeEnvironmentVariables": want["RuntimeEnvironmentVariables"],
                    "RuntimeEnvironmentSecrets": want["RuntimeEnvironmentSecrets"],
                },
            },
        },
        "InstanceConfiguration": {
            "Cpu": want["Cpu"],
            "Memory": want["Memory"],
            "InstanceRoleArn": want["InstanceRoleArn"],
        },
        "HealthCheckConfiguration": want["HealthCheck"],
    }
    if op == "create":
        body["ServiceName"] = want["ServiceName"]
    elif op == "update":
        body["ServiceArn"] = _env("ARN")
    else:
        raise SystemExit(f"deploy_lib: unknown service operation {op!r}")
    return body


def write_private(path: str, doc: dict[str, Any]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.chmod(path, 0o600)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "get":
        value = _dig(json.load(sys.stdin), args[0])
        print("" if value is None else value if isinstance(value, str) else json.dumps(value))
    elif cmd == "find-service":
        services = json.load(sys.stdin).get("ServiceSummaryList") or []
        print(next((s.get("ServiceArn", "") for s in services if s.get("ServiceName") == args[0]), ""))
    elif cmd == "image-tags":
        for detail in json.load(sys.stdin).get("imageDetails") or []:
            for tag in detail.get("imageTags") or []:
                print(tag)
    elif cmd == "desired":
        print(json.dumps(desired(), indent=2, sort_keys=True))
    elif cmd == "current":
        print(json.dumps(current(json.load(sys.stdin)), indent=2, sort_keys=True))
    elif cmd == "diff":
        a = Path(args[0]).read_text(encoding="utf-8").splitlines()
        b = Path(args[1]).read_text(encoding="utf-8").splitlines()
        lines = list(difflib.unified_diff(a, b, "current", "desired", lineterm=""))
        print("\n".join(lines) if lines else "(no changes)")
    elif cmd == "service-input":
        want = json.loads(Path(args[1]).read_text(encoding="utf-8"))
        write_private(args[2], service_input(args[0], want))
    elif cmd == "secret-input":
        name, path = args
        if name not in SECRET_NAMES:
            raise SystemExit(f"deploy_lib: {name} is not a known secret")
        write_private(
            path,
            {
                "Name": f"/{_env('SERVICE')}/{name}",
                "Type": "SecureString",
                "Value": _env(name),
                "Overwrite": True,
            },
        )
    else:
        print(f"deploy_lib: unknown command {cmd!r}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
