"""JSON helpers for scripts/deploy_aws.sh.

The shell script calls this instead of `aws ... --query` and hand-built JSON strings, so that
quoting is never an issue and secret values are only ever read from the environment and written
to private files, never put on a command line.

Subcommands:
  get PATH                  read JSON on stdin, print the value at a dotted PATH ("" when absent)
  output KEY                read `cloudformation describe-stacks` JSON on stdin, print stack output KEY ("" if absent)
  param KEY                 read `describe-stacks` JSON on stdin, print stack parameter KEY ("" if absent)
  image-digest              read `ecr describe-images` JSON on stdin, print the first image's digest ("" if none)
  default-subnets           read `ec2 describe-subnets` JSON on stdin, print one default subnet per availability
                            zone (sorted by zone, at most two) comma-separated; exit 1 if there are fewer than two
  params OUT                write the stack parameters (--parameters file://OUT) from the environment
  reuse-params OUT          read `describe-stacks` JSON on stdin; write parameters that keep every current value
                            except ImageUri, which becomes $IMAGE_REF (used by rollback)
  changes [--update]        read `cloudformation describe-change-set` JSON on stdin, print one line per change,
                            marking Replace/Remove as DESTRUCTIVE; exit 3 if a stateful resource would be
                            replaced or removed (with --update, also when a new state file system would be added:
                            the service would move to an empty one)
  owned-state               read `cloudformation describe-stack-resources` JSON on stdin; print "FileSystem <id>"
                            and "LogGroup <name>" for the state resources the stack still holds; exit 2 when the
                            input holds no StackResources list (the resources could not be read: fail closed)
  ever-deployed             read `cloudformation describe-stack-events` JSON on stdin; exit 0 if the stack itself
                            ever reached CREATE_COMPLETE, UPDATE_COMPLETE, UPDATE_ROLLBACK_COMPLETE or IMPORT_COMPLETE,
                            1 if it never did, 2 when the input holds no StackEvents list (history unreadable)
  retained-fs NAME          read `efs describe-file-systems` JSON on stdin; print the id of the one available file
                            system tagged Name=NAME ("" if none); exit 1 if there are several, 2 when the input
                            holds no FileSystems list
  manifest-config           read `ecr batch-get-image` JSON on stdin; print the config digest of the image's manifest
                            (the image id docker reports for it); exit 1 if there is none
  retained-log-group NAME   read `logs describe-log-groups` JSON on stdin; print NAME if that log group exists
  change-set-empty          read `describe-change-set` JSON on stdin; exit 0 if it failed only because nothing changes
  secret-input NAME FILE    write --cli-input-json for `ssm put-parameter` of env var NAME to FILE (0600)
  repo-slug PYPROJECT       print the GitHub repository ("owner/name") this checkout deploys, from the committed
                            [project.urls] Repository of PYPROJECT; exit 2 when it names no GitHub repository
  image-job                 read a run's `actions/runs/ID/jobs` JSON on stdin; print the id of its image job (the
                            job named "image", or "<caller> / image" when called as a reusable workflow); exit 1 if
                            there is none, 2 when the input holds no jobs list
  verify-run [--current-run] RUN JOBS ANNOTATIONS REPO RUN_ID SHA IMAGE_ID
                            check, from GitHub API answers saved in files, that CI run RUN_ID of REPO verified the
                            image IMAGE_ID of commit SHA: the run exists in REPO (not a fork), was started by a push
                            or a manual dispatch, is for commit SHA, concluded success (with --current-run, the
                            deploy is a job of that run: a run still queued or in progress is accepted), its image job
                            succeeded, and that job's own annotation (title kharness-verified-image) names exactly
                            IMAGE_ID. Print the run's URL; exit 1 with one line per problem otherwise
  record-field NAME         read a verified-digest record (image=... run=... commit=...) on stdin; print field NAME
  record-run-id REPO        read a verified-digest record on stdin; print the id of the CI run its run URL names;
                            exit 1 when the URL is not a run of REPO
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from typing import Any

SECRET_NAMES = (
    "KHARNESS_ADMIN_TOKEN_SHA256",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
)
# stack parameter that says whether the optional provider key secret is injected
KEY_FLAGS = {
    "ANTHROPIC_API_KEY": "AnthropicKey",
    "OPENAI_API_KEY": "OpenAIKey",
    "GEMINI_API_KEY": "GeminiKey",
    "DEEPSEEK_API_KEY": "DeepSeekKey",
}
# resources whose replacement or removal loses data: the state file system and the log history
STATEFUL_TYPES = frozenset({"AWS::EFS::FileSystem", "AWS::Logs::LogGroup"})
NO_CHANGES = ("didn't contain changes", "No updates are to be performed")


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


def _stack(described: dict[str, Any]) -> dict[str, Any]:
    stacks = described.get("Stacks") or []
    return stacks[0] if stacks else {}


def stack_value(described: dict[str, Any], section: str, key: str) -> str:
    kind = "Output" if section == "Outputs" else "Parameter"
    for item in _stack(described).get(section) or []:
        if item.get(f"{kind}Key") == key:
            return str(item.get(f"{kind}Value", ""))
    return ""


def default_subnets(described: dict[str, Any]) -> list[str]:
    by_zone: dict[str, str] = {}
    for s in described.get("Subnets") or []:
        if s.get("DefaultForAz") and s.get("AvailabilityZone") and s.get("SubnetId"):
            by_zone.setdefault(s["AvailabilityZone"], s["SubnetId"])
    return [by_zone[z] for z in sorted(by_zone)][:2]


def params() -> list[dict[str, str]]:
    values = {
        "ImageUri": _env("IMAGE_REF"),
        "VpcId": _env("VPC_ID"),
        "SubnetIds": _env("SUBNET_IDS"),
        "CertificateArn": os.environ.get("CERTIFICATE_ARN", ""),
        "DomainName": os.environ.get("DOMAIN_NAME", ""),
        "HealthCheckPath": _env("HEALTH_PATH"),
        "ConfigPath": _env("CONFIG_IN_IMAGE"),
        "Cpu": _env("CPU"),
        "Memory": _env("MEMORY"),
        "AllowedCidr": _env("ALLOWED_CIDR"),
        "LogRetentionDays": _env("LOG_RETENTION_DAYS"),
        # a retained state file system / log group to reattach ("" = the stack creates its own)
        "ExistingFileSystemId": os.environ.get("EXISTING_FS_ID", ""),
        "ExistingLogGroupName": os.environ.get("EXISTING_LOG_GROUP", ""),
    }
    for name, flag in KEY_FLAGS.items():
        values[flag] = "true" if os.environ.get(name) else "false"
    return [{"ParameterKey": k, "ParameterValue": v} for k, v in values.items()]


def reuse_params(described: dict[str, Any]) -> list[dict[str, Any]]:
    keys = [p["ParameterKey"] for p in _stack(described).get("Parameters") or [] if p.get("ParameterKey")]
    if "ImageUri" not in keys:
        raise SystemExit("deploy_lib: the stack has no ImageUri parameter")
    out: list[dict[str, Any]] = [{"ParameterKey": k, "UsePreviousValue": True} for k in keys if k != "ImageUri"]
    out.append({"ParameterKey": "ImageUri", "ParameterValue": _env("IMAGE_REF")})
    return out


def changes(described: dict[str, Any], update: bool = False) -> tuple[list[str], bool]:
    lines, stateful = [], False
    for change in described.get("Changes") or []:
        rc = change.get("ResourceChange") or {}
        action, replacement = rc.get("Action", "?"), rc.get("Replacement")
        rtype, logical = rc.get("ResourceType", "?"), rc.get("LogicalResourceId", "?")
        replaced = action == "Modify" and replacement in ("True", "Conditional")
        # on an update, a new state file system means the task would mount an empty one instead of the current one
        new_state = update and action == "Add" and rtype == "AWS::EFS::FileSystem"
        destructive = action == "Remove" or replaced or new_state
        verb = action
        if replaced:
            verb = "Replace" if replacement == "True" else "Replace (conditional)"
        mark = "DESTRUCTIVE " if destructive else ""
        note = " - the service would move to a new, empty state file system" if new_state else ""
        lines.append(f"  {mark}{verb:<22} {logical} ({rtype}){note}")
        stateful = stateful or (destructive and rtype in STATEFUL_TYPES)
    return lines or ["  (no changes)"], stateful


DEPLOYED_STATUSES = frozenset(
    {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "IMPORT_COMPLETE", "IMPORT_ROLLBACK_COMPLETE"}
)
STATE_LOGICAL_IDS = {"AWS::EFS::FileSystem": "FileSystem", "AWS::Logs::LogGroup": "LogGroup"}


class Unreadable(Exception):
    """The input does not hold what the command reads: the caller must stop, never assume an empty answer."""


def _list(described: Any, key: str) -> list[Any]:
    value = described.get(key) if isinstance(described, dict) else None
    if not isinstance(value, list):
        raise Unreadable(f"the input holds no {key} list")
    return value


def owned_state(described: dict[str, Any]) -> list[tuple[str, str]]:
    """(kind, physical id) of the state file system and log group a stack still holds (not yet deleted)."""
    out = []
    for r in _list(described, "StackResources"):
        kind = STATE_LOGICAL_IDS.get(r.get("ResourceType", ""))
        pid = r.get("PhysicalResourceId") or ""
        if kind and pid and r.get("ResourceStatus") != "DELETE_COMPLETE":
            out.append((kind, pid))
    return out


def ever_deployed(described: dict[str, Any]) -> bool:
    """The stack itself (not one of its resources) once reached a deployed *_COMPLETE state."""
    return any(
        e.get("ResourceType") == "AWS::CloudFormation::Stack" and e.get("ResourceStatus") in DEPLOYED_STATUSES
        for e in _list(described, "StackEvents")
    )


def retained_fs(described: dict[str, Any], name: str) -> list[str]:
    ids = []
    for fs in _list(described, "FileSystems"):
        tags = {t.get("Key"): t.get("Value") for t in fs.get("Tags") or []}
        named = tags.get("Name") == name or fs.get("Name") == name
        if named and fs.get("LifeCycleState", "available") == "available":
            ids.append(str(fs.get("FileSystemId", "")))
    return [i for i in ids if i]


def manifest_config(described: dict[str, Any]) -> str:
    """The config digest in the first image's manifest (`ecr batch-get-image`): the image id of what the tag holds."""
    for image in _list(described, "images"):
        try:
            manifest = json.loads(image.get("imageManifest") or "")
        except ValueError:
            continue
        config = manifest.get("config") if isinstance(manifest, dict) else None
        if isinstance(config, dict) and isinstance(config.get("digest"), str):
            return str(config["digest"])
    return ""


# The CI image job writes `::notice title=<IMAGE_ANNOTATION>::<image id>` (checks.yml): GitHub stores it as an
# annotation of that job's check run, which only a workflow run of the repository itself can create.
IMAGE_ANNOTATION = "kharness-verified-image"
IMAGE_JOB = "image"
CI_EVENTS = frozenset({"push", "workflow_dispatch"})
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "startup_failure", "action_required", "stale"})
RUNNING_STATUSES = frozenset({"queued", "in_progress"})
_SLUG = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_RUN_URL = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/([0-9]+)$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


def repo_slug(pyproject: str) -> str:
    """The GitHub repository the committed project metadata names ([project.urls] Repository): the only repository
    whose CI runs may vouch for an image. Read from the checkout, never from the environment."""
    urls = tomllib.loads(pyproject).get("project", {}).get("urls", {})
    m = _SLUG.match(str(urls.get("Repository", "")))
    if m is None:
        raise Unreadable("pyproject.toml names no GitHub repository in [project.urls] Repository")
    return m.group(1)


def image_job(jobs_doc: Any) -> dict[str, Any] | None:
    """The run's image job: "image", or "<caller job> / image" when checks.yml runs as a reusable workflow."""
    found = [
        j
        for j in _list(jobs_doc, "jobs")
        if isinstance(j, dict) and (j.get("name") == IMAGE_JOB or str(j.get("name", "")).endswith(f" / {IMAGE_JOB}"))
    ]
    return found[0] if len(found) == 1 else None


def run_problems(
    run: Any,
    jobs_doc: Any,
    annotations: Any,
    repo: str,
    run_id: str,
    sha: str,
    image_id: str,
    *,
    current_run: bool = False,
) -> list[str]:
    """Why GitHub's own answers do not show that CI run `run_id` of `repo` verified `image_id` built from `sha`.

    The run must have concluded success (completed). The one exception is `current_run`: the deploy is a job of run
    `run_id` itself, which cannot have concluded while that job runs, so a run still queued or in progress (no
    conclusion yet) is accepted there; its image job must still have succeeded and annotated the image, and the jobs
    the deploy job `needs` have passed. Any other conclusion (neutral, skipped, action_required, ...) is refused.
    """
    if not isinstance(run, dict):
        return ["the GitHub API returned no workflow run"]
    problems: list[str] = []
    full = str((run.get("repository") or {}).get("full_name", ""))
    head = str((run.get("head_repository") or {}).get("full_name", ""))
    if str(run.get("id")) != run_id:
        problems.append(f"the GitHub API answered run {run.get('id')!r}, not run {run_id}")
    if full.lower() != repo.lower():
        problems.append(f"run {run_id} belongs to {full or 'no repository'}, not {repo}")
    if head.lower() != repo.lower():
        problems.append(f"run {run_id} built code from {head or 'no repository'}, not from {repo}")
    if run.get("event") not in CI_EVENTS:
        problems.append(f"run {run_id} was started by {run.get('event')!r}, not by a push or a manual dispatch")
    if not _SHA.match(sha) or run.get("head_sha") != sha:
        problems.append(f"run {run_id} is for commit {run.get('head_sha')!r}, not {sha!r}")
    conclusion, status = run.get("conclusion"), run.get("status")
    if conclusion == "success" and status == "completed":
        pass
    elif conclusion is None and current_run and status in RUNNING_STATUSES:
        pass  # the deploy is a job of this very run: it has not concluded yet, its image job is checked below
    elif conclusion is None:
        why = "it is not the run this deploy is a job of" if not current_run else f"its status is {status!r}"
        problems.append(f"run {run_id} has not concluded success ({why})")
    elif conclusion in FAILED_CONCLUSIONS:
        problems.append(f"run {run_id} concluded {conclusion}")
    else:
        problems.append(f"run {run_id} concluded {conclusion!r}, not success")
    try:
        job = image_job(jobs_doc)
    except Unreadable as exc:
        return [*problems, f"the jobs of run {run_id}: {exc}"]
    if job is None:
        return [*problems, f"run {run_id} has no single {IMAGE_JOB!r} job"]
    if job.get("conclusion") != "success":
        problems.append(f"the image job of run {run_id} concluded {job.get('conclusion')!r}, not success")
    if str(job.get("run_id", run_id)) != run_id or (job.get("head_sha") not in (None, sha)):
        problems.append(f"the image job does not belong to run {run_id} at commit {sha}")
    if not isinstance(annotations, list):
        return [*problems, "the GitHub API returned no annotation list for the image job"]
    named = {
        str(a.get("message", "")).strip()
        for a in annotations
        if isinstance(a, dict) and a.get("title") == IMAGE_ANNOTATION and a.get("annotation_level") == "notice"
    }
    if not _IMAGE_ID.match(image_id):
        problems.append(f"{image_id!r} is not an image id (sha256:<64 hex>)")
    elif named != {image_id}:
        shown = ", ".join(sorted(named)) or "no image"
        problems.append(f"the image job of run {run_id} verified {shown}, not {image_id}")
    return problems


def parse_record(value: str) -> dict[str, str]:
    """The fields of a verified-digest record: "image=<id> run=<url> commit=<sha>"."""
    out: dict[str, str] = {}
    for part in value.split():
        key, sep, val = part.partition("=")
        if sep:
            out[key] = val
    return out


def record_run_id(value: str, repo: str) -> str:
    m = _RUN_URL.match(parse_record(value).get("run", ""))
    if m is None or m.group(1).lower() != repo.lower():
        raise Unreadable(f"the record names no CI run of {repo}")
    return m.group(2)


def _load(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_private(path: str, doc: Any) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.chmod(path, 0o600)


def main(argv: list[str]) -> int:
    try:
        return _main(argv)
    except ValueError as exc:  # stdin was not JSON (json.JSONDecodeError is a ValueError)
        print(f"deploy_lib: {argv[0]}: the input is not valid JSON ({exc})", file=sys.stderr)
        return 2
    except Unreadable as exc:
        print(f"deploy_lib: {argv[0]}: {exc}", file=sys.stderr)
        return 2


def _main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "get":
        value = _dig(json.load(sys.stdin), args[0])
        print("" if value is None else value if isinstance(value, str) else json.dumps(value))
    elif cmd == "output":
        print(stack_value(json.load(sys.stdin), "Outputs", args[0]))
    elif cmd == "param":
        print(stack_value(json.load(sys.stdin), "Parameters", args[0]))
    elif cmd == "image-digest":
        details = json.load(sys.stdin).get("imageDetails") or []
        print(details[0].get("imageDigest", "") if details else "")
    elif cmd == "default-subnets":
        subnets = default_subnets(json.load(sys.stdin))
        print(",".join(subnets))
        return 0 if len(subnets) == 2 else 1
    elif cmd == "params":
        write_private(args[0], params())
    elif cmd == "reuse-params":
        write_private(args[0], reuse_params(json.load(sys.stdin)))
    elif cmd == "changes":
        lines, stateful = changes(json.load(sys.stdin), update="--update" in args)
        print("\n".join(lines))
        return 3 if stateful else 0
    elif cmd == "owned-state":
        for kind, pid in owned_state(json.load(sys.stdin)):
            print(kind, pid)
    elif cmd == "ever-deployed":
        return 0 if ever_deployed(json.load(sys.stdin)) else 1
    elif cmd == "retained-fs":
        ids = retained_fs(json.load(sys.stdin), args[0])
        print(ids[0] if len(ids) == 1 else "")
        return 1 if len(ids) > 1 else 0
    elif cmd == "manifest-config":
        config = manifest_config(json.load(sys.stdin))
        print(config)
        return 0 if config else 1
    elif cmd == "retained-log-group":
        groups = _list(json.load(sys.stdin), "logGroups")
        print(args[0] if any(g.get("logGroupName") == args[0] for g in groups) else "")
    elif cmd == "change-set-empty":
        reason = str(json.load(sys.stdin).get("StatusReason") or "")
        return 0 if any(s in reason for s in NO_CHANGES) else 1
    elif cmd == "secret-input":
        name, path = args
        if name not in SECRET_NAMES:
            raise SystemExit(f"deploy_lib: {name} is not a known secret")
        write_private(
            path,
            {
                "Name": f"/{_env('STACK')}/{name}",
                "Type": "SecureString",
                "Value": _env(name),
                "Overwrite": True,
            },
        )
    elif cmd == "repo-slug":
        with open(args[0], encoding="utf-8") as f:
            print(repo_slug(f.read()))
    elif cmd == "image-job":
        job = image_job(json.load(sys.stdin))
        if job is None:
            return 1
        print(job.get("id", ""))
    elif cmd == "verify-run":
        current = args[:1] == ["--current-run"]
        run_path, jobs_path, ann_path, repo, run_id, sha, image_id = args[1:] if current else args
        run = _load(run_path)
        problems = run_problems(
            run, _load(jobs_path), _load(ann_path), repo, run_id, sha, image_id, current_run=current
        )
        url = str(run.get("html_url", "")) if isinstance(run, dict) else ""
        m = _RUN_URL.match(url)
        if not problems and (m is None or m.group(1).lower() != repo.lower() or m.group(2) != run_id):
            problems.append(f"run {run_id} has no URL of a {repo} run ({url!r})")
        for p in problems:
            print(f"deploy_lib: {p}", file=sys.stderr)
        if problems:
            return 1
        print(url)
    elif cmd == "record-field":
        print(parse_record(sys.stdin.read()).get(args[0], ""))
    elif cmd == "record-run-id":
        try:
            print(record_run_id(sys.stdin.read(), args[0]))
        except Unreadable as exc:
            print(f"deploy_lib: {exc}", file=sys.stderr)
            return 1
    else:
        print(f"deploy_lib: unknown command {cmd!r}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
