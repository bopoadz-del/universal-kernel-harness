#!/usr/bin/env bash
# Deploy the harness to AWS ECS Fargate with CloudFormation (deploy/cloudformation.yaml): one task behind an
# application load balancer, state on EFS, logs in CloudWatch, secrets in SSM Parameter Store.
#
# Usage:
#   scripts/deploy_aws.sh validate         check tools, config, secrets and the template; touch nothing in AWS
#   scripts/deploy_aws.sh plan             create a change set, print it (Replace/Remove marked DESTRUCTIVE),
#                                          then delete it; change nothing. A stack that apply would delete and
#                                          recreate is reported too, DESTRUCTIVE when it holds state. It says
#                                          which image apply would deploy: a tag not in ECR is pushed only by
#                                          the CI run that verified it; outside CI, apply needs a CI-verified tag
#   scripts/deploy_aws.sh apply            push the CI-verified image, deploy it by digest, wait, gate on /api/ready
#   scripts/deploy_aws.sh rollback [TAG]   redeploy the previous image (recorded in SSM) or the image TAG in ECR;
#                                          either must be a digest a CI run verified
#
# State: AWS itself. The stack, ECS cluster and service, ECR repository and SSM prefix are all named
# $KHARNESS_STACK. Secrets are SSM SecureString parameters /$KHARNESS_STACK/<NAME>; the image the service runs
# and the one it ran before are recorded in /$KHARNESS_STACK/deploy/current-image and .../previous-image.
#
# Image (apply): images are always deployed as repository@sha256:digest, never by a mutable tag, and only a digest
# that a CI run verified. The record of verified digests is SSM: /$KHARNESS_STACK/deploy/verified/sha256-<hex>, one
# String parameter per digest (value: the image id, the CI run's URL and the commit). Environment variables prove
# nothing (anyone can set GITHUB_ACTIONS and GITHUB_RUN_ID): every CI run is checked through the GitHub API
# (api.github.com, with GITHUB_TOKEN or GH_TOKEN, read-only: actions and checks) against the repository the
# committed pyproject.toml names ([project.urls] Repository). The run must exist in that repository (not a fork),
# have been started by a push or a manual dispatch, be for the commit (this checkout must be a git checkout at it), have
# concluded success (only the run this deploy job belongs to may still be in progress), and its image job must have
# succeeded and annotated (title kharness-verified-image, written by checks.yml) exactly the image id. If GitHub
# cannot be asked or does not confirm all of it, nothing is recorded or deployed (fail closed).
#   KHARNESS_IMAGE_ARCHIVE + KHARNESS_EXPECT_IMAGE_ID   (CI only) the `docker save` archive of the verified image and
#                            its image id, with GITHUB_RUN_ID and GITHUB_SHA naming the run and commit to check. The
#                            run is checked first; the loaded image must have that id and pass
#                            scripts/check_image.py; it is pushed as IMAGE_TAG, or, when IMAGE_TAG is already in ECR
#                            (tags are immutable), the image ECR holds under it must have that same image id (its
#                            manifest's config digest). Then the digest is recorded as verified.
#   neither                  IMAGE_TAG must already be in ECR, and its digest must be on the verified record (a CI
#                            run verified it before). Nothing is built or pushed here.
#   Before any deploy or rollback the record is checked again: its CI run is re-verified through the GitHub API for
#   the record's image id, and ECR's manifest for the digest must name that image id. Any other digest is refused
#   before the stack is touched. The ECR tag is IMAGE_TAG (default: 12-character git sha).
#
# Environment:
#   AWS_REGION (or AWS_DEFAULT_REGION)       required
#   KHARNESS_ADMIN_TOKEN_SHA256              required except for rollback; 64 hex characters (`kharness token`)
#   GITHUB_TOKEN (or GH_TOKEN)               apply and rollback: a token that can read this repository's Actions
#                                            runs and check-run annotations (in CI: the workflow's own token)
#   ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY / DEEPSEEK_API_KEY   at least one, unless KHARNESS_ALLOW_NO_PROVIDER=1
#                                            (then the load balancer and the gate check /api/health instead)
#   KHARNESS_STACK (kernel-harness), KHARNESS_CPU (1024), KHARNESS_MEMORY (2048),
#   KHARNESS_VPC_ID + KHARNESS_SUBNET_IDS (two comma-separated public subnets in two zones; default: the
#     default VPC and its default subnets), KHARNESS_CERTIFICATE_ARN + KHARNESS_DOMAIN_NAME (HTTPS; both or
#     neither; without them apply refuses unless KHARNESS_ALLOW_HTTP=1, because bearer tokens would cross the
#     internet in clear text), KHARNESS_ALLOWED_CIDR (0.0.0.0/0: who may reach the load balancer),
#     KHARNESS_LOG_RETENTION_DAYS (30; 7, 14, 30, 60, 90, 180 or 365),
#     KHARNESS_CONFIG_FILE (deploy/harness.json, validated locally), KHARNESS_ALLOW_DESTRUCTIVE=1
#     (let apply replace or remove the state file system or log group, or delete and recreate a stack that was
#     deployed before or holds state), KHARNESS_EXISTING_FILE_SYSTEM_ID (a retained file system to mount when the
#     stack is created; default: the one the old stack held, or the one tagged Name=<stack>-state),
#     KHARNESS_WAIT_SECONDS (1800)
#
# Deleting and recreating a stack (ROLLBACK_COMPLETE, ROLLBACK_FAILED, DELETE_FAILED: it cannot be updated) never
# loses state: the EFS file system and the log group have DeletionPolicy Retain (a DELETE_FAILED stack is deleted
# with --retain-resources for them), and the new stack mounts the retained file system and logs to the retained
# group (template parameters ExistingFileSystemId / ExistingLogGroupName, filled here; the retained file system is
# checked before the old stack is deleted). Only a first creation that never completed (ROLLBACK_COMPLETE, no
# completed create or update in its events, no state held) is deleted without asking. Any other recreate is
# DESTRUCTIVE for everything else in the stack (load balancer and its DNS name, service, roles): plan says so and
# apply refuses unless KHARNESS_ALLOW_DESTRUCTIVE=1. If the stack's resources or event history cannot be read, the
# script stops (fail closed); it never assumes an empty answer.
#
# Secret values are never put on a command line: each goes to `aws ssm put-parameter` through a 0600 temp
# file (--cli-input-json file://...) in a 0700 temp dir that is removed on exit.
#
# Re-running is safe and resumes: every step checks what exists first (repository, image tag, stack state,
# leftover change sets), waits for an operation already in progress, and an empty change set is a no-op.
set -euo pipefail
shopt -s inherit_errexit # a failure inside $(...) stops the script too (a die in a read helper stops the run)

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LIB="$ROOT/scripts/deploy_lib.py"
# the commit this checkout is at (40 hex); fails when $ROOT is not a git checkout. The checkout is this script's own
# tree, so git is told to read it whoever owns it (safe.directory, given on the command line for this tree only)
git_head() {
  local real sha
  real="$(cd "$ROOT" && pwd -P)"
  # the tree must be a checkout of its own (not a copy sitting inside some other repository)
  [ "$(git -c safe.directory="$real" -C "$real" rev-parse --show-toplevel 2>/dev/null)" = "$real" ] || return 1
  sha="$(git -c safe.directory="$real" -C "$real" rev-parse --verify -q 'HEAD^{commit}' 2>/dev/null)" || return 1
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1
  echo "$sha"
}
TEMPLATE="$ROOT/deploy/cloudformation.yaml"
MODE="${1:-apply}"
ROLLBACK_TAG="${2:-}"

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
STACK="${KHARNESS_STACK:-kernel-harness}"
CONFIG_FILE="${KHARNESS_CONFIG_FILE:-$ROOT/deploy/harness.json}"
CONFIG_IN_IMAGE="${KHARNESS_CONFIG_IN_IMAGE:-/app/deploy/harness.json}"
CPU="${KHARNESS_CPU:-1024}"
MEMORY="${KHARNESS_MEMORY:-2048}"
CERTIFICATE_ARN="${KHARNESS_CERTIFICATE_ARN:-}"
DOMAIN_NAME="${KHARNESS_DOMAIN_NAME:-}"
ALLOW_HTTP="${KHARNESS_ALLOW_HTTP:-0}"
ALLOWED_CIDR="${KHARNESS_ALLOWED_CIDR:-0.0.0.0/0}"
LOG_RETENTION_DAYS="${KHARNESS_LOG_RETENTION_DAYS:-30}"
WAIT_SECONDS="${KHARNESS_WAIT_SECONDS:-1800}"
POLL_SECONDS="${KHARNESS_POLL_SECONDS:-10}"
SECRET_NAMES=(KHARNESS_ADMIN_TOKEN_SHA256 ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY DEEPSEEK_API_KEY)
CS_PREFIX="kharness-"

# Required tool versions (checked before anything else runs).
MIN_AWS="2.0.0"
MIN_DOCKER="20.10.0"
MIN_PYTHON="3.12.0"

die() { echo "deploy: $1" >&2; exit "${2:-1}"; }
say() { echo "deploy: $*"; }
# an IPv4 CIDR: four octets 0-255 (decimal, no leading-zero octal surprises) and a prefix length 0-32
valid_cidr() {
  [[ "$1" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})/([0-9]{1,2})$ ]] || return 1
  local i
  for i in 1 2 3 4; do
    ((10#${BASH_REMATCH[i]} <= 255)) || return 1
  done
  ((10#${BASH_REMATCH[5]} <= 32))
}

TMP="$(mktemp -d)"
chmod 700 "$TMP"
trap 'rm -rf "$TMP"' EXIT

case "$MODE" in
  validate|plan|apply) [ -z "$ROLLBACK_TAG" ] || die "$MODE takes no argument" 2 ;;
  rollback) ;;
  *) die "unknown mode '$MODE' (use validate, plan, apply or rollback [TAG])" 2 ;;
esac

# ---------------------------------------------------------------- tools
version_ge() { # $1 >= $2, dotted numeric
  python3 - "$1" "$2" <<'PY'
import sys
def parse(v):
    return [int(p) for p in (v.split(".") + ["0", "0", "0"])[:3]]
sys.exit(0 if parse(sys.argv[1]) >= parse(sys.argv[2]) else 1)
PY
}
need_tool() { # name, found version, minimum
  [ -n "$2" ] || die "$1 version could not be read (need >= $3)" 2
  version_ge "$2" "$3" || die "$1 $2 is too old (need >= $3)" 2
}
command -v python3 >/dev/null || die "python3 not found (need >= $MIN_PYTHON)" 2
need_tool python3 "$(python3 -c 'import platform; print(platform.python_version())')" "$MIN_PYTHON"
command -v aws >/dev/null || die "aws CLI not found (need >= $MIN_AWS)" 2
need_tool aws "$(aws --version 2>&1 | sed -n 's#^aws-cli/\([0-9][0-9.]*\).*#\1#p')" "$MIN_AWS"
if [ "$MODE" = apply ] && [ -n "${KHARNESS_IMAGE_ARCHIVE:-}" ]; then # docker loads, checks and pushes the archive
  command -v docker >/dev/null || die "docker not found (need >= $MIN_DOCKER)" 2
  need_tool docker "$(docker version --format '{{.Client.Version}}' 2>/dev/null | sed 's/[^0-9.].*//')" "$MIN_DOCKER"
fi
if [ "$MODE" = apply ] || [ "$MODE" = rollback ]; then
  command -v curl >/dev/null || die "curl not found" 2
fi

# ---------------------------------------------------------------- validation (before any AWS call)
[ -n "$REGION" ] || die "set AWS_REGION" 2
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
[[ "$STACK" =~ ^[A-Za-z][A-Za-z0-9-]{2,31}$ ]] \
  || die "KHARNESS_STACK '$STACK' is not a valid stack name (a letter, then 3-32 letters, digits or hyphens)" 2
[ -f "$TEMPLATE" ] || die "template $TEMPLATE not found" 2
TAG_RE='^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$'
HAVE_PROVIDER=0
for name in ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY DEEPSEEK_API_KEY; do
  [ -z "${!name:-}" ] || HAVE_PROVIDER=1
done
if [ "$MODE" != rollback ]; then
  [ -n "${KHARNESS_ADMIN_TOKEN_SHA256:-}" ] || die "set KHARNESS_ADMIN_TOKEN_SHA256 (run: kharness token)" 2
  [[ "$KHARNESS_ADMIN_TOKEN_SHA256" =~ ^[0-9a-f]{64}$ ]] \
    || die "KHARNESS_ADMIN_TOKEN_SHA256 must be 64 lower-case hex characters (a sha256), not the token itself" 2
  if [ "$HAVE_PROVIDER" = 0 ] && [ "${KHARNESS_ALLOW_NO_PROVIDER:-0}" != 1 ]; then
    die "no provider key set (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY or DEEPSEEK_API_KEY); set KHARNESS_ALLOW_NO_PROVIDER=1 to deploy a service that cannot answer" 2
  fi
  [ -f "$CONFIG_FILE" ] || die "config $CONFIG_FILE not found" 2
  REQ=()
  [ "${KHARNESS_ALLOW_NO_PROVIDER:-0}" = 1 ] || REQ=(--require-provider)
  if ! PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" python3 -m kharness check-config --config "$CONFIG_FILE" "${REQ[@]}"; then
    die "config $CONFIG_FILE failed validation" 2
  fi
  if [ -n "$CERTIFICATE_ARN" ] || [ -n "$DOMAIN_NAME" ]; then
    [[ "$CERTIFICATE_ARN" =~ ^arn:aws[a-z-]*:acm:[a-z0-9-]+:[0-9]{12}:certificate/[A-Za-z0-9-]+$ ]] \
      || die "KHARNESS_CERTIFICATE_ARN must be an ACM certificate ARN when HTTPS is wanted" 2
    [[ "$DOMAIN_NAME" =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] \
      || die "KHARNESS_DOMAIN_NAME (the host name the certificate covers) is required with KHARNESS_CERTIFICATE_ARN" 2
  elif [ "$ALLOW_HTTP" != 1 ]; then
    die "no KHARNESS_CERTIFICATE_ARN: the load balancer would serve plain HTTP and bearer tokens would travel in clear text; set KHARNESS_CERTIFICATE_ARN and KHARNESS_DOMAIN_NAME, or KHARNESS_ALLOW_HTTP=1 for a trial" 2
  fi
  valid_cidr "$ALLOWED_CIDR" || die "KHARNESS_ALLOWED_CIDR must be an IPv4 CIDR such as 203.0.113.0/24" 2
  [[ "$LOG_RETENTION_DAYS" =~ ^(7|14|30|60|90|180|365)$ ]] \
    || die "KHARNESS_LOG_RETENTION_DAYS must be 7, 14, 30, 60, 90, 180 or 365" 2
  [[ "$CPU" =~ ^(512|1024|2048|4096)$ ]] || die "KHARNESS_CPU must be 512, 1024, 2048 or 4096" 2
  [[ "$MEMORY" =~ ^(1024|2048|3072|4096|8192)$ ]] || die "KHARNESS_MEMORY must be 1024, 2048, 3072, 4096 or 8192" 2
  TAG="${IMAGE_TAG:-$(git_head | cut -c1-12 || true)}"
  [ -n "$TAG" ] || die "set IMAGE_TAG (no git checkout to take it from)" 2
else
  TAG="$ROLLBACK_TAG"
fi
[ -z "$TAG" ] || [[ "$TAG" =~ $TAG_RE ]] || die "'$TAG' is not a valid image tag" 2
HEALTH_PATH=/api/ready
[ "$HAVE_PROVIDER" = 1 ] || HEALTH_PATH=/api/health # no provider allowed: readiness is expected to be 503

if [ "$MODE" = validate ]; then
  if command -v cfn-lint >/dev/null; then
    cfn-lint "$TEMPLATE" || die "cfn-lint found problems in $TEMPLATE" 2
    say "cfn-lint: $TEMPLATE is clean"
  else
    say "cfn-lint not installed; template lint skipped (pip install -r requirements-dev.lock to get it)"
  fi
  say "validation passed (tools, config, admin token hash, provider keys, HTTPS settings, template)"
  exit 0
fi

# ---------------------------------------------------------------- AWS helpers
awsj() { aws "$@" --output json; }
jget() { python3 "$LIB" get "$1"; }

ACCOUNT="$(awsj sts get-caller-identity | jget Account)"
[ -n "$ACCOUNT" ] || die "could not read the AWS account id"
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
REPO_URI="$REGISTRY/$STACK"
say "mode $MODE, account $ACCOUNT, region $REGION, stack $STACK"

describe_stack() { # the stack's JSON; '{}' only when it does not exist. Any other failure stops (fail closed)
  local err="$TMP/describe-stacks.err"
  if ! awsj cloudformation describe-stacks --stack-name "$STACK" 2>"$err"; then
    grep -q "does not exist" "$err" || die "cannot read stack $STACK: $(tail -n 1 "$err")"
    echo '{}'
  fi
}
read_aws() { # OUT_FILE WHAT ARGS...: a read whose answer decides something; failing to read it stops the run
  local out="$1" what="$2"
  shift 2
  awsj "$@" > "$out" 2> "$out.err" || die "cannot read $what ($(tail -n 1 "$out.err")); stopping without changing anything"
}
verified_param() { echo "/$STACK/deploy/verified/${1/:/-}"; } # DIGEST -> its SSM record name
is_recorded() { [ -n "$(ssm_value "$(verified_param "$1")")" ]; } # plan only: apply re-verifies the record

# ---------------------------------------------------------------- CI runs, checked through the GitHub API
GITHUB_API="https://api.github.com"
GH_REPO=""
github_repo() { # GH_REPO: the repository the committed pyproject.toml names (never taken from the environment)
  [ -z "$GH_REPO" ] || return 0
  GH_REPO="$(python3 "$LIB" repo-slug "$ROOT/pyproject.toml")" \
    || die "pyproject.toml names no GitHub repository ([project.urls] Repository); cannot check any CI run" 2
  if [ -n "${GITHUB_REPOSITORY:-}" ] && [ "${GITHUB_REPOSITORY,,}" != "${GH_REPO,,}" ]; then
    die "this run is in $GITHUB_REPOSITORY, but this checkout deploys only images verified by CI runs of $GH_REPO" 2
  fi
}
gh_get() { # API_PATH OUT_FILE: a GitHub API read whose answer decides something; failing to read it stops the run
  local token="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
  [ -n "$token" ] || die "set GITHUB_TOKEN (or GH_TOKEN) to a token that can read $GH_REPO's Actions runs: a CI run is trusted only once the GitHub API confirms it" 2
  # the token goes to curl in a private header file, never on the command line
  [ -f "$TMP/gh-auth" ] || { (umask 077; printf 'Authorization: Bearer %s\n' "$token" > "$TMP/gh-auth"); }
  curl -fsS --proto '=https' --max-time 30 -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" -H "@$TMP/gh-auth" -o "$2" "$GITHUB_API/$1" 2> "$2.err" \
    || die "cannot read $GITHUB_API/$1 ($(tail -n 1 "$2.err")); a CI run that cannot be checked is not trusted; nothing was changed"
}
# verify_ci_run RUN_ID IMAGE_ID SHA: print the run's URL when GitHub confirms that run RUN_ID of GH_REPO built and
# verified IMAGE_ID from commit SHA; otherwise stop
verify_ci_run() {
  local id="$1" image="$2" sha="$3" job
  github_repo
  [[ "$id" =~ ^[0-9]+$ ]] || die "'$id' is not a GitHub Actions run id" 2
  gh_get "repos/$GH_REPO/actions/runs/$id" "$TMP/run-$id.json"
  gh_get "repos/$GH_REPO/actions/runs/$id/jobs?per_page=100" "$TMP/jobs-$id.json"
  job="$(python3 "$LIB" image-job < "$TMP/jobs-$id.json")" \
    || die "CI run $id of $GH_REPO has no single image job; it verified no image"
  [[ "$job" =~ ^[0-9]+$ ]] || die "CI run $id of $GH_REPO: the image job has no id"
  gh_get "repos/$GH_REPO/check-runs/$job/annotations?per_page=100" "$TMP/annotations-$id.json"
  # the run this deploy is a job of has not concluded yet (this job is part of it): only that run may be accepted
  # while still in progress; any other run must have concluded success. The GitHub API still confirms the run (repo,
  # event, commit, image job and its annotation), so a spoofed GITHUB_RUN_ID gains nothing but a run of this
  # repository whose image job verified exactly this image and that has not failed yet.
  local current=()
  [ "${GITHUB_ACTIONS:-}" != true ] || [ "$id" != "${GITHUB_RUN_ID:-}" ] || current=(--current-run)
  python3 "$LIB" verify-run ${current[@]+"${current[@]}"} "$TMP/run-$id.json" "$TMP/jobs-$id.json" \
    "$TMP/annotations-$id.json" "$GH_REPO" "$id" "$sha" "$image" \
    || die "GitHub does not confirm that CI run $id of $GH_REPO verified image $image from commit $sha; refusing it"
}
# verified_by_ci DIGEST WHAT: the digest is on the verified record, the record's CI run is confirmed by the GitHub
# API for the record's image id and commit, and ECR's manifest for the digest names that image id; otherwise stop
verified_by_ci() {
  local digest="$1" what="$2" record image run_id commit ecr_image
  record="$(ssm_value "$(verified_param "$digest")")"
  [ -n "$record" ] || die "refusing to $what $REPO_URI@$digest: no CI run verified that digest (no $(verified_param "$digest"))" 2
  github_repo
  image="$(python3 "$LIB" record-field image <<<"$record")"
  commit="$(python3 "$LIB" record-field commit <<<"$record")"
  run_id="$(python3 "$LIB" record-run-id "$GH_REPO" <<<"$record")" \
    || die "refusing to $what $REPO_URI@$digest: its verified record names no CI run of $GH_REPO"
  verify_ci_run "$run_id" "$image" "$commit" > "$TMP/run-url"
  read_aws "$TMP/manifest-$run_id.json" "the manifest of $REPO_URI@$digest" ecr batch-get-image --repository-name "$STACK" \
    --image-ids "imageDigest=$digest" --accepted-media-types application/vnd.docker.distribution.manifest.v2+json \
    application/vnd.oci.image.manifest.v1+json
  ecr_image="$(python3 "$LIB" manifest-config < "$TMP/manifest-$run_id.json")" \
    || die "ECR returned no image manifest for $REPO_URI@$digest; cannot tell which image it is"
  [ "$ecr_image" = "$image" ] \
    || die "refusing to $what $REPO_URI@$digest: ECR holds image $ecr_image under it, not $image, the image CI run $run_id verified"
  say "$digest: image $image, verified by CI run $(cat "$TMP/run-url") (confirmed by the GitHub API)"
}
stack_status() { describe_stack | jget Stacks.0.StackStatus; }
digest_for_tag() { # print the digest of TAG in ECR, or nothing
  { awsj ecr describe-images --repository-name "$STACK" --image-ids "imageTag=$1" 2>/dev/null || echo '{}'; } \
    | python3 "$LIB" image-digest
}
ssm_value() { { awsj ssm get-parameter --name "$1" 2>/dev/null || echo '{}'; } | jget Parameter.Value; }
put_record() { awsj ssm put-parameter --name "$1" --type String --value "$2" --overwrite >/dev/null; }

wait_stack_settled() { # wait while the stack is in an *_IN_PROGRESS state (another run, or an interrupted one)
  local waited=0 status
  status="$(stack_status)"
  while [[ "$status" == *_IN_PROGRESS && "$status" != REVIEW_IN_PROGRESS ]]; do
    [ "$waited" -lt "$WAIT_SECONDS" ] || die "stack $STACK still $status after ${WAIT_SECONDS}s; re-run later"
    say "stack is $status; waiting" >&2
    sleep "$POLL_SECONDS"
    waited=$((waited + POLL_SECONDS))
    status="$(stack_status)"
  done
  echo "$status"
}

delete_leftover_change_sets() { # from an interrupted earlier run
  local names
  names="$({ awsj cloudformation list-change-sets --stack-name "$STACK" 2>/dev/null || echo '{}'; } \
    | python3 -c 'import json,sys; [print(s["ChangeSetName"]) for s in json.load(sys.stdin).get("Summaries", []) if s.get("ChangeSetName", "").startswith(sys.argv[1])]' "$CS_PREFIX")"
  for cs in $names; do
    awsj cloudformation delete-change-set --stack-name "$STACK" --change-set-name "$cs" >/dev/null
    say "deleted leftover change set $cs"
  done
}

# create_change_set TYPE PARAMS_FILE: sets CS (its name) and CS_EMPTY (1 when nothing would change)
create_change_set() {
  CS="${CS_PREFIX}${MODE}-$(date +%s)-$$"
  CS_EMPTY=0
  awsj cloudformation create-change-set --stack-name "$STACK" --change-set-name "$CS" --change-set-type "$1" \
    --template-body "file://$TEMPLATE" --parameters "file://$2" --capabilities CAPABILITY_IAM \
    --description "scripts/deploy_aws.sh $MODE" >/dev/null
  if ! aws cloudformation wait change-set-create-complete --stack-name "$STACK" --change-set-name "$CS" 2>/dev/null; then
    awsj cloudformation describe-change-set --stack-name "$STACK" --change-set-name "$CS" > "$TMP/cs.json"
    if python3 "$LIB" change-set-empty < "$TMP/cs.json"; then
      CS_EMPTY=1 # a failed (empty) change set stays listed until deleted
      awsj cloudformation delete-change-set --stack-name "$STACK" --change-set-name "$CS" >/dev/null
    else
      awsj cloudformation delete-change-set --stack-name "$STACK" --change-set-name "$CS" >/dev/null || true
      die "change set failed: $(jget StatusReason < "$TMP/cs.json")"
    fi
  fi
}

# show_change_set: print the changes; returns 3 when a stateful resource would be replaced or removed
show_change_set() {
  if [ "$CS_EMPTY" = 1 ]; then
    say "change set: no changes"
    return 0
  fi
  say "change set $CS:"
  local rc=0
  local flag=()
  [ "$CS_TYPE" != UPDATE ] || flag=(--update)
  awsj cloudformation describe-change-set --stack-name "$STACK" --change-set-name "$CS" \
    | python3 "$LIB" changes ${flag[@]+"${flag[@]}"} || rc=$?
  return "$rc"
}

drop_change_set() { awsj cloudformation delete-change-set --stack-name "$STACK" --change-set-name "$CS" >/dev/null; }

discover_network() { # VPC_ID, SUBNET_IDS: given, or the default VPC and one default subnet in each of two zones
  VPC_ID="${KHARNESS_VPC_ID:-}"
  SUBNET_IDS="${KHARNESS_SUBNET_IDS:-}"
  if [ -z "$VPC_ID" ]; then
    VPC_ID="$(awsj ec2 describe-vpcs --filters Name=is-default,Values=true | jget Vpcs.0.VpcId)"
    [ -n "$VPC_ID" ] || die "no default VPC in $REGION; set KHARNESS_VPC_ID and KHARNESS_SUBNET_IDS" 2
  fi
  if [ -z "$SUBNET_IDS" ]; then
    SUBNET_IDS="$(awsj ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC_ID" Name=default-for-az,Values=true \
      | python3 "$LIB" default-subnets)" \
      || die "VPC $VPC_ID has default subnets in fewer than two availability zones; set KHARNESS_SUBNET_IDS" 2
  fi
  [[ "$SUBNET_IDS" =~ ^subnet-[0-9a-f]+,subnet-[0-9a-f]+$ ]] \
    || die "KHARNESS_SUBNET_IDS must be two subnet ids separated by a comma" 2
  say "network: $VPC_ID, subnets $SUBNET_IDS"
  export VPC_ID SUBNET_IDS
}

# ---------------------------------------------------------------- stack state
STATUS="$(wait_stack_settled)"
case "$STATUS" in
  "") CS_TYPE=CREATE ;;
  REVIEW_IN_PROGRESS) CS_TYPE=CREATE ;; # an earlier plan or interrupted create left only change sets
  ROLLBACK_COMPLETE|ROLLBACK_FAILED|DELETE_FAILED)
    # a stack whose creation failed cannot be updated; apply deletes it (the file system is retained) and recreates
    CS_TYPE=RECREATE ;;
  UPDATE_ROLLBACK_FAILED)
    die "stack $STACK is UPDATE_ROLLBACK_FAILED; fix the cause, run 'aws cloudformation continue-update-rollback --stack-name $STACK', then re-run" ;;
  *) CS_TYPE=UPDATE ;;
esac
[ "$STATUS" = "" ] || delete_leftover_change_sets
OLD_IMAGE=""
[ "$CS_TYPE" != UPDATE ] || OLD_IMAGE="$(describe_stack | python3 "$LIB" param ImageUri)"

# ---------------------------------------------------------------- state: the file system and log group to keep
EXISTING_FS_ID="${KHARNESS_EXISTING_FILE_SYSTEM_ID:-}"
EXISTING_LOG_GROUP=""
RECREATE_DESTRUCTIVE=0
RECREATE_WHY=""
OWNED=""
if [ "$CS_TYPE" = UPDATE ]; then
  # keep what the stack mounts now; a different value would move the service to another file system
  [ -n "$EXISTING_FS_ID" ] || EXISTING_FS_ID="$(describe_stack | python3 "$LIB" param ExistingFileSystemId)"
  EXISTING_LOG_GROUP="$(describe_stack | python3 "$LIB" param ExistingLogGroupName)"
elif [ "$CS_TYPE" = RECREATE ]; then
  # what the stack holds and whether it was ever deployed decide whether deleting it is destructive: if either
  # cannot be read, stop (never assume an empty answer)
  read_aws "$TMP/resources.json" "the resources of stack $STACK" cloudformation describe-stack-resources --stack-name "$STACK"
  OWNED="$(python3 "$LIB" owned-state < "$TMP/resources.json")" \
    || die "cannot tell which state resources stack $STACK holds; stopping without changing anything"
  OLD_FS="$(sed -n 's/^FileSystem //p' <<<"$OWNED")"
  OLD_LG="$(sed -n 's/^LogGroup //p' <<<"$OWNED")"
  [ -n "$OLD_FS" ] || OLD_FS="$(describe_stack | python3 "$LIB" param ExistingFileSystemId)"
  [ -n "$OLD_LG" ] || OLD_LG="$(describe_stack | python3 "$LIB" param ExistingLogGroupName)"
  read_aws "$TMP/events.json" "the event history of stack $STACK" cloudformation describe-stack-events --stack-name "$STACK"
  rc=0
  python3 "$LIB" ever-deployed < "$TMP/events.json" || rc=$?
  case "$rc" in
    0) RECREATE_WHY="it was deployed before" ;;
    1) ;;
    *) die "cannot tell from its event history whether stack $STACK was ever deployed; stopping without changing anything" ;;
  esac
  # only a first creation that never completed (ROLLBACK_COMPLETE) can be deleted without loss
  [ "$STATUS" = ROLLBACK_COMPLETE ] \
    || RECREATE_WHY="${RECREATE_WHY:+$RECREATE_WHY; }status $STATUS is not a failed first creation"
  [ -z "$OLD_FS" ] || RECREATE_WHY="${RECREATE_WHY:+$RECREATE_WHY; }it holds state file system $OLD_FS"
  [ -z "$OLD_LG" ] || RECREATE_WHY="${RECREATE_WHY:+$RECREATE_WHY; }it holds log group $OLD_LG"
  [ -z "$RECREATE_WHY" ] || RECREATE_DESTRUCTIVE=1
  [ -n "$EXISTING_FS_ID" ] || EXISTING_FS_ID="$OLD_FS"
  EXISTING_LOG_GROUP="$OLD_LG"
fi

find_retained() { # fill EXISTING_FS_ID / EXISTING_LOG_GROUP from what a deleted stack left behind (Retain)
  local rc
  if [ -z "$EXISTING_FS_ID" ]; then
    read_aws "$TMP/file-systems.json" "the EFS file systems (looking for one tagged Name=$STACK-state)" \
      efs describe-file-systems
    rc=0
    EXISTING_FS_ID="$(python3 "$LIB" retained-fs "$STACK-state" < "$TMP/file-systems.json")" || rc=$?
    case "$rc" in
      0) ;;
      1) die "several file systems are tagged Name=$STACK-state; set KHARNESS_EXISTING_FILE_SYSTEM_ID to the one that holds the state" 2 ;;
      *) die "the EFS file system list could not be read; stopping without changing anything" ;;
    esac
  fi
  if [ -z "$EXISTING_LOG_GROUP" ]; then
    read_aws "$TMP/log-groups.json" "the CloudWatch log groups (looking for /ecs/$STACK)" \
      logs describe-log-groups --log-group-name-prefix "/ecs/$STACK"
    EXISTING_LOG_GROUP="$(python3 "$LIB" retained-log-group "/ecs/$STACK" < "$TMP/log-groups.json")" \
      || die "the CloudWatch log group list could not be read; stopping without changing anything"
  fi
}

check_retained_fs() { # a file system the new stack is to mount must exist
  [ -z "$EXISTING_FS_ID" ] || awsj efs describe-file-systems --file-system-id "$EXISTING_FS_ID" >/dev/null 2>&1 \
    || die "the retained state file system $EXISTING_FS_ID does not exist; restore it from AWS Backup (see README, Recovery) or set KHARNESS_EXISTING_FILE_SYSTEM_ID" 2
}

say_retained() {
  if [ -n "$EXISTING_FS_ID" ]; then
    say "the new stack mounts the retained state file system $EXISTING_FS_ID (its files are kept)"
  else
    say "the new stack creates a new, empty state file system"
  fi
  [ -z "$EXISTING_LOG_GROUP" ] || say "the new stack logs to the retained log group $EXISTING_LOG_GROUP"
}

# ---------------------------------------------------------------- plan (read-only: the change set is deleted)
if [ "$MODE" = plan ]; then
  if [ "$CS_TYPE" = RECREATE ]; then
    if [ "$RECREATE_DESTRUCTIVE" = 1 ]; then
      say "DESTRUCTIVE Delete and recreate stack $STACK (status $STATUS; $RECREATE_WHY)"
      say "  deleted and created again: the load balancer (a new DNS name), service, task definition, roles, security groups, mount targets and access point"
      say "  kept: the state file system ${EXISTING_FS_ID:-(none)} and log group ${EXISTING_LOG_GROUP:-(none)} are retained and reattached to the new stack"
      say "apply will refuse unless KHARNESS_ALLOW_DESTRUCTIVE=1"
    else
      say "stack $STACK is $STATUS: its creation failed and it holds no state; apply will delete it and create it again"
    fi
    say "plan only: nothing was changed"
    exit 0
  fi
  [ "$CS_TYPE" != CREATE ] || find_retained
  discover_network
  DIGEST="$(digest_for_tag "$TAG")"
  if [ -n "$DIGEST" ]; then
    IMAGE_REF="$REPO_URI@$DIGEST"
    if is_recorded "$DIGEST"; then
      say "image tag $TAG is already in ECR and on the verified record; apply deploys $IMAGE_REF once the GitHub API confirms the CI run that verified it"
    else
      say "image tag $TAG is already in ECR but no CI run verified $DIGEST; apply deploys it only from the CI run whose verified image it is"
    fi
  else
    if [ -n "${KHARNESS_IMAGE_ARCHIVE:-}" ]; then
      say "image tag $TAG is not in ECR; apply will push this run's image archive as $REPO_URI:$TAG and deploy it by digest, only once the GitHub API confirms that CI run ${GITHUB_RUN_ID:-(none)} verified that image"
    else
      say "image tag $TAG is not in ECR; apply deploys only a CI-verified tag, so here it would refuse: run the deploy-aws workflow (mode apply) or CI on main, which pushes the image it verified, then apply with that IMAGE_TAG"
    fi
    if [ -n "$OLD_IMAGE" ]; then
      IMAGE_REF="$OLD_IMAGE"
      say "the changes below are those apply would make besides the image (a new task definition)"
    else
      IMAGE_REF="$REPO_URI:$TAG"
    fi
  fi
  export IMAGE_REF STACK CPU MEMORY CONFIG_IN_IMAGE HEALTH_PATH CERTIFICATE_ARN DOMAIN_NAME EXISTING_FS_ID EXISTING_LOG_GROUP
  export ALLOWED_CIDR LOG_RETENTION_DAYS
  python3 "$LIB" params "$TMP/params.json"
  if [ "$CS_TYPE" = CREATE ]; then
    say "stack $STACK does not exist; apply will create it:"
    say_retained
  else
    say "stack $STACK exists; changes on apply:"
  fi
  create_change_set "$CS_TYPE" "$TMP/params.json"
  rc=0
  show_change_set || rc=$?
  [ "$CS_EMPTY" = 1 ] || drop_change_set
  # a CREATE change set makes an empty REVIEW_IN_PROGRESS stack: remove it again if this plan made it
  if [ -z "$STATUS" ]; then
    awsj cloudformation delete-stack --stack-name "$STACK" >/dev/null
  fi
  [ "$rc" != 3 ] || say "apply would replace or remove the state file system or the log group; it will refuse unless KHARNESS_ALLOW_DESTRUCTIVE=1"
  for name in "${SECRET_NAMES[@]}"; do
    [ -z "${!name:-}" ] || say "apply will write SSM SecureString /$STACK/$name (value not shown)"
  done
  say "plan only: nothing was changed"
  exit 0
fi

# ---------------------------------------------------------------- rollback: which image
if [ "$MODE" = rollback ]; then
  [ "$CS_TYPE" = UPDATE ] || die "stack $STACK is not deployed (status: ${STATUS:-none}); nothing to roll back" 2
  if [ -n "$TAG" ]; then
    DIGEST="$(digest_for_tag "$TAG")"
    [ -n "$DIGEST" ] || die "image tag $TAG is not in ECR repository $STACK; cannot roll back to it" 2
    IMAGE_REF="$REPO_URI@$DIGEST"
  else
    IMAGE_REF="$(ssm_value "/$STACK/deploy/previous-image")"
    [ -n "$IMAGE_REF" ] || die "no previous image recorded in /$STACK/deploy/previous-image; pass a tag: rollback TAG" 2
  fi
  [ "$IMAGE_REF" != "$OLD_IMAGE" ] || die "the service already runs $IMAGE_REF" 2
  [[ "$IMAGE_REF" =~ @(sha256:[0-9a-f]{64})$ ]] || die "refusing to roll back to $IMAGE_REF: not a digest reference"
  verified_by_ci "${BASH_REMATCH[1]}" "roll back to"
  export IMAGE_REF
  describe_stack | python3 "$LIB" reuse-params "$TMP/params.json"
  HEALTH_PATH="$(describe_stack | python3 "$LIB" param HealthCheckPath)"
  HEALTH_PATH="${HEALTH_PATH:-/api/ready}"
  DOMAIN_NAME="$(describe_stack | python3 "$LIB" param DomainName)"
  say "rolling back from $OLD_IMAGE to $IMAGE_REF"
fi

# ---------------------------------------------------------------- apply: image, pushed and deployed by digest
if [ "$MODE" = apply ]; then
  if [ "$RECREATE_DESTRUCTIVE" = 1 ] && [ "${KHARNESS_ALLOW_DESTRUCTIVE:-0}" != 1 ]; then
    die "DESTRUCTIVE: stack $STACK is $STATUS and cannot be updated; recreating it deletes the load balancer, service and roles ($RECREATE_WHY). The state file system and log group would be retained and reattached. Nothing was changed; run plan to see it, and set KHARNESS_ALLOW_DESTRUCTIVE=1 to allow it"
  fi
  discover_network
  if ! awsj ecr describe-repositories --repository-names "$STACK" >/dev/null 2>&1; then
    awsj ecr create-repository --repository-name "$STACK" --image-scanning-configuration scanOnPush=true \
      --image-tag-mutability IMMUTABLE >/dev/null
    say "created ECR repository $STACK"
  fi
  DIGEST="$(digest_for_tag "$TAG")"
  [ -z "$DIGEST" ] || [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] \
    || die "ECR reports $DIGEST for $REPO_URI:$TAG: not a digest reference (sha256:<64 hex>); refusing to deploy it"
  if [ -n "${KHARNESS_IMAGE_ARCHIVE:-}" ]; then
    # the image a CI run verified: only that run may push it and record its digest as verified, and the GitHub API,
    # not the environment, must confirm that run
    { [ -n "${GITHUB_RUN_ID:-}" ] && [ -n "${GITHUB_SHA:-}" ]; } \
      || die "an image archive is deployed only by the CI run that verified it (GITHUB_RUN_ID, GITHUB_SHA, confirmed through the GitHub API); outside CI, apply deploys an IMAGE_TAG a CI run already verified" 2
    [ -n "${KHARNESS_EXPECT_IMAGE_ID:-}" ] || die "KHARNESS_EXPECT_IMAGE_ID (the verified image id) is required with KHARNESS_IMAGE_ARCHIVE" 2
    [[ "$KHARNESS_EXPECT_IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || die "KHARNESS_EXPECT_IMAGE_ID must be sha256:<64 hex>" 2
    # the deploy script, template and config come from this checkout: it must be the commit the CI run built and
    # tested. A tree git cannot read as a checkout is refused (fail closed): CI always deploys from a git checkout
    HEAD_SHA="$(git_head)" \
      || die "$ROOT is not a git checkout (or git cannot read it); the deploy must run from the checkout of commit $GITHUB_SHA that CI run $GITHUB_RUN_ID built, so it refuses to go on" 2
    [ "$HEAD_SHA" = "$GITHUB_SHA" ] \
      || die "this checkout is at $HEAD_SHA, not $GITHUB_SHA, the commit of CI run $GITHUB_RUN_ID" 2
    RUN_URL="$(verify_ci_run "$GITHUB_RUN_ID" "$KHARNESS_EXPECT_IMAGE_ID" "$GITHUB_SHA")"
    say "the GitHub API confirms CI run $RUN_URL verified image $KHARNESS_EXPECT_IMAGE_ID"
    [ -f "$KHARNESS_IMAGE_ARCHIVE" ] || die "image archive $KHARNESS_IMAGE_ARCHIVE not found" 2
    LOCAL_IMAGE="$(docker load -i "$KHARNESS_IMAGE_ARCHIVE" | sed -n 's/^Loaded image\( ID\)\{0,1\}: //p' | tail -1)"
    [ -n "$LOCAL_IMAGE" ] || die "docker load printed no image name for $KHARNESS_IMAGE_ARCHIVE"
    IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$LOCAL_IMAGE")"
    [ "$IMAGE_ID" = "$KHARNESS_EXPECT_IMAGE_ID" ] \
      || die "image $LOCAL_IMAGE is $IMAGE_ID, not the verified image $KHARNESS_EXPECT_IMAGE_ID; refusing to push it"
    python3 "$ROOT/scripts/check_image.py" --image "$LOCAL_IMAGE" || die "image $LOCAL_IMAGE failed the image checks"
    if [ -n "$DIGEST" ]; then
      # tags are immutable, so nothing is pushed; the image ECR holds under the tag must be the verified one
      read_aws "$TMP/manifest.json" "the manifest of $REPO_URI:$TAG" ecr batch-get-image --repository-name "$STACK" \
        --image-ids "imageDigest=$DIGEST" --accepted-media-types application/vnd.docker.distribution.manifest.v2+json \
        application/vnd.oci.image.manifest.v1+json
      ECR_IMAGE_ID="$(python3 "$LIB" manifest-config < "$TMP/manifest.json")" \
        || die "ECR returned no image manifest for $REPO_URI:$TAG ($DIGEST); cannot tell which image it is"
      [ "$ECR_IMAGE_ID" = "$KHARNESS_EXPECT_IMAGE_ID" ] \
        || die "image tag $TAG is already in ECR as $DIGEST, image $ECR_IMAGE_ID, which is not the image this CI run verified ($KHARNESS_EXPECT_IMAGE_ID); refusing to deploy it (use a new IMAGE_TAG)"
      say "image tag $TAG already in ECR (tags are immutable) and holds the verified image $IMAGE_ID; nothing pushed"
    else
      aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
      docker tag "$LOCAL_IMAGE" "$REPO_URI:$TAG"
      docker push "$REPO_URI:$TAG"
      DIGEST="$(digest_for_tag "$TAG")"
      [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] \
        || die "pushed $REPO_URI:$TAG but ECR reports ${DIGEST:-no digest} for it: not a digest reference"
      say "pushed image $IMAGE_ID as $REPO_URI:$TAG ($DIGEST)"
    fi
    put_record "$(verified_param "$DIGEST")" "image=$IMAGE_ID run=$RUN_URL commit=$GITHUB_SHA"
    say "recorded $DIGEST as verified by CI run $RUN_URL"
  else
    [ -n "$DIGEST" ] \
      || die "image tag $TAG is not in ECR; apply deploys only an image a CI run verified: run the deploy-aws workflow (mode apply), or pass an IMAGE_TAG a CI run already pushed" 2
    say "image tag $TAG is in ECR as $DIGEST; nothing built or pushed here"
  fi
  # the gate: only a digest on the verified record is deployed
  verified_by_ci "$DIGEST" "deploy"
  IMAGE_REF="$REPO_URI@$DIGEST"
  export IMAGE_REF STACK CPU MEMORY CONFIG_IN_IMAGE HEALTH_PATH CERTIFICATE_ARN DOMAIN_NAME
  export ALLOWED_CIDR LOG_RETENTION_DAYS

  # secrets (values via 0600 files only), before the task that reads them starts
  for name in "${SECRET_NAMES[@]}"; do
    [ -n "${!name:-}" ] || continue
    python3 "$LIB" secret-input "$name" "$TMP/secret.json"
    awsj ssm put-parameter --cli-input-json "file://$TMP/secret.json" >/dev/null
    rm -f "$TMP/secret.json"
  done
  if [ "$CS_TYPE" = RECREATE ]; then
    # the retained file system the new stack is to mount must exist before the old stack is deleted
    find_retained
    check_retained_fs
    RETAIN=()
    if [ "$STATUS" = DELETE_FAILED ]; then # only a DELETE_FAILED stack takes --retain-resources
      grep -q '^FileSystem ' <<<"$OWNED" && RETAIN+=(FileSystem)
      grep -q '^LogGroup ' <<<"$OWNED" && RETAIN+=(LogGroup)
    fi
    if [ "$RECREATE_DESTRUCTIVE" = 1 ]; then
      say "DESTRUCTIVE (allowed by KHARNESS_ALLOW_DESTRUCTIVE=1): deleting stack $STACK ($STATUS; $RECREATE_WHY) to create it again; its state file system and log group are retained"
    else
      say "stack $STACK is $STATUS (its creation failed, it holds no state); deleting it so it can be created again"
    fi
    awsj cloudformation delete-stack --stack-name "$STACK" ${RETAIN[@]+--retain-resources "${RETAIN[@]}"} >/dev/null
    aws cloudformation wait stack-delete-complete --stack-name "$STACK" || die "stack $STACK could not be deleted"
    CS_TYPE=CREATE
  fi
  if [ "$CS_TYPE" = CREATE ]; then
    find_retained
    check_retained_fs
    say_retained
  fi
  export EXISTING_FS_ID EXISTING_LOG_GROUP
  python3 "$LIB" params "$TMP/params.json"
fi

# ---------------------------------------------------------------- apply / rollback: change set, execute, wait
# deploy by digest only: a tag can be moved, a digest names exactly the image that was checked
[[ "$IMAGE_REF" =~ ^[^@[:space:]]+@sha256:[0-9a-f]{64}$ ]] || die "refusing to deploy $IMAGE_REF: not a digest reference (repository@sha256:<64 hex>)"
create_change_set "$CS_TYPE" "$TMP/params.json"
rc=0
show_change_set || rc=$?
if [ "$rc" = 3 ] && [ "${KHARNESS_ALLOW_DESTRUCTIVE:-0}" != 1 ]; then
  drop_change_set
  die "the change would replace or remove the state file system or the log group; nothing was changed (set KHARNESS_ALLOW_DESTRUCTIVE=1 to allow it)"
fi
if [ "$CS_EMPTY" = 1 ]; then
  say "nothing to change in the stack; the service already runs $IMAGE_REF"
else
  awsj cloudformation execute-change-set --stack-name "$STACK" --change-set-name "$CS" >/dev/null
  if [ "$CS_TYPE" = CREATE ]; then WAITER=stack-create-complete; else WAITER=stack-update-complete; fi
  if ! aws cloudformation wait "$WAITER" --stack-name "$STACK"; then
    die "stack $STACK did not reach ${WAITER%-complete} complete (status $(stack_status)); CloudFormation rolls a failed update back by itself; see: aws cloudformation describe-stack-events --stack-name $STACK"
  fi
fi
# record what runs now and what ran before, so `rollback` (no TAG) can undo this change
if [ -n "$OLD_IMAGE" ] && [ "$OLD_IMAGE" != "$IMAGE_REF" ]; then
  put_record "/$STACK/deploy/previous-image" "$OLD_IMAGE"
  say "recorded previous image $OLD_IMAGE (undo with: $0 rollback)"
fi
put_record "/$STACK/deploy/current-image" "$IMAGE_REF"

# ---------------------------------------------------------------- wait for the service, then gate on readiness
STACK_JSON="$(describe_stack)"
CLUSTER="$(python3 "$LIB" output ClusterName <<<"$STACK_JSON")"
SERVICE="$(python3 "$LIB" output ServiceName <<<"$STACK_JSON")"
URL="$(python3 "$LIB" output Url <<<"$STACK_JSON")"
ALB_DNS="$(python3 "$LIB" output LoadBalancerDns <<<"$STACK_JSON")"
{ [ -n "$CLUSTER" ] && [ -n "$SERVICE" ] && [ -n "$URL" ]; } || die "stack $STACK has no ClusterName/ServiceName/Url outputs"
aws ecs wait services-stable --cluster "$CLUSTER" --services "$SERVICE" \
  || die "service $SERVICE did not become stable; the deployment circuit breaker rolls a failing task back. Roll back with: $0 rollback"
say "service stable, url $URL"
CURL_ARGS=(-fsS --max-time 10)
# with HTTPS the certificate names DOMAIN_NAME: connect to the load balancer but check the certificate for the
# domain, which works before the DNS record exists
[ -z "$DOMAIN_NAME" ] || CURL_ARGS+=(--connect-to "$DOMAIN_NAME:443:$ALB_DNS:443")
ok=0
for _ in $(seq 1 "${KHARNESS_GATE_TRIES:-12}"); do
  if curl "${CURL_ARGS[@]}" "$URL$HEALTH_PATH" > "$TMP/gate.json"; then ok=1; break; fi
  sleep "$POLL_SECONDS"
done
[ "$ok" = 1 ] || die "post-deploy gate $URL$HEALTH_PATH failed; the service runs $IMAGE_REF but is not ready. Roll back with: $0 rollback"
cat "$TMP/gate.json"; echo
say "deployed $IMAGE_REF; $HEALTH_PATH passed"
[ -z "${GITHUB_OUTPUT:-}" ] || { echo "url=$URL"; echo "image=$IMAGE_REF"; } >> "$GITHUB_OUTPUT"
