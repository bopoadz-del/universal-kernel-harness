#!/usr/bin/env bash
# Deploy the harness to AWS App Runner (image in ECR, secrets in SSM Parameter Store).
#
# Usage:
#   scripts/deploy_aws.sh validate         check tools, config and secrets; touch nothing in AWS
#   scripts/deploy_aws.sh plan             print a diff of the running service config vs the desired one; change nothing
#   scripts/deploy_aws.sh apply            build + push the image (unless the tag is already in ECR), then create/update
#   scripts/deploy_aws.sh rollback [TAG]   point the service at an image already in ECR (default: the previous one)
#
# Declared state: AWS itself is the state backend. The service is whatever App Runner reports for
# the service named $KHARNESS_SERVICE; images live in the ECR repository of the same name; secrets
# live under /$KHARNESS_SERVICE/ in SSM; the image that was live before the last change is recorded
# in the SSM String parameter /$KHARNESS_SERVICE/deploy/previous-image (used by `rollback` with no TAG).
#
# Environment:
#   AWS_REGION (or AWS_DEFAULT_REGION)       required
#   KHARNESS_ADMIN_TOKEN_SHA256              required, 64 hex characters (from `kharness token`)
#   ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY   at least one, unless KHARNESS_ALLOW_NO_PROVIDER=1
#   IMAGE_TAG                                default: 12-character git sha
#   KHARNESS_SERVICE (kernel-harness), KHARNESS_CPU (1 vCPU), KHARNESS_MEMORY (2 GB),
#   KHARNESS_CONFIG_FILE (deploy/harness.json, validated locally), KHARNESS_WAIT_SECONDS (900)
#
# Secret values are never put on a command line: each goes to `aws ssm put-parameter` through a
# 0600 temp file (--cli-input-json file://...) in a 0700 temp dir that is removed on exit.
#
# Re-running is safe: every step checks what exists first (repo, image tag, roles, parameters,
# service) and waits for an in-progress operation before changing the service.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LIB="$ROOT/scripts/deploy_lib.py"
MODE="${1:-apply}"
ROLLBACK_TAG="${2:-}"

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
SERVICE="${KHARNESS_SERVICE:-kernel-harness}"
CONFIG_FILE="${KHARNESS_CONFIG_FILE:-$ROOT/deploy/harness.json}"
CONFIG_IN_IMAGE="${KHARNESS_CONFIG_IN_IMAGE:-/app/deploy/harness.json}"
CPU="${KHARNESS_CPU:-1 vCPU}"
MEMORY="${KHARNESS_MEMORY:-2 GB}"
WAIT_SECONDS="${KHARNESS_WAIT_SECONDS:-900}"
POLL_SECONDS="${KHARNESS_POLL_SECONDS:-10}"
SECRET_NAMES=(KHARNESS_ADMIN_TOKEN_SHA256 ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY)

# Required tool versions (checked before anything else runs).
MIN_AWS="2.0.0"
MIN_DOCKER="20.10.0"
MIN_PYTHON="3.11.0"

die() { echo "deploy: $1" >&2; exit "${2:-1}"; }
say() { echo "deploy: $*"; }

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
if [ "$MODE" = apply ]; then
  command -v docker >/dev/null || die "docker not found (need >= $MIN_DOCKER)" 2
  need_tool docker "$(docker version --format '{{.Client.Version}}' 2>/dev/null | sed 's/[^0-9.].*//')" "$MIN_DOCKER"
fi
if [ "$MODE" = apply ] || [ "$MODE" = rollback ]; then
  command -v curl >/dev/null || die "curl not found" 2
fi

# ---------------------------------------------------------------- validation (before any AWS call)
[ -n "$REGION" ] || die "set AWS_REGION" 2
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AWS_PAGER=""
[[ "$SERVICE" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{3,39}$ ]] || die "KHARNESS_SERVICE '$SERVICE' is not a valid App Runner service name" 2
[ -n "${KHARNESS_ADMIN_TOKEN_SHA256:-}" ] || die "set KHARNESS_ADMIN_TOKEN_SHA256 (run: kharness token)" 2
[[ "$KHARNESS_ADMIN_TOKEN_SHA256" =~ ^[0-9a-f]{64}$ ]] \
  || die "KHARNESS_ADMIN_TOKEN_SHA256 must be 64 lower-case hex characters (a sha256), not the token itself" 2
HAVE_PROVIDER=0
for name in ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY; do
  [ -z "${!name:-}" ] || HAVE_PROVIDER=1
done
if [ "$HAVE_PROVIDER" = 0 ] && [ "${KHARNESS_ALLOW_NO_PROVIDER:-0}" != 1 ]; then
  die "no provider key set (ANTHROPIC_API_KEY, OPENAI_API_KEY or GEMINI_API_KEY); set KHARNESS_ALLOW_NO_PROVIDER=1 to deploy a service that cannot answer" 2
fi
[ -f "$CONFIG_FILE" ] || die "config $CONFIG_FILE not found" 2
REQ=()
[ "${KHARNESS_ALLOW_NO_PROVIDER:-0}" = 1 ] || REQ=(--require-provider)
if ! PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}" python3 -m kharness check-config --config "$CONFIG_FILE" "${REQ[@]}"; then
  die "config $CONFIG_FILE failed validation" 2
fi
TAG_RE='^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$'
if [ "$MODE" = rollback ]; then
  TAG="$ROLLBACK_TAG"
else
  TAG="${IMAGE_TAG:-$(git -C "$ROOT" rev-parse --short=12 HEAD 2>/dev/null || true)}"
  [ -n "$TAG" ] || die "set IMAGE_TAG (no git checkout to take it from)" 2
fi
[ -z "$TAG" ] || [[ "$TAG" =~ $TAG_RE ]] || die "'$TAG' is not a valid image tag" 2
if [ "$MODE" = validate ]; then
  say "validation passed (tools, config, admin token hash, provider keys)"
  exit 0
fi

# ---------------------------------------------------------------- AWS helpers
awsj() { aws "$@" --output json; }
jget() { python3 "$LIB" get "$1"; }

ACCOUNT="$(awsj sts get-caller-identity | jget Account)"
[ -n "$ACCOUNT" ] || die "could not read the AWS account id"
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
export SERVICE REGION ACCOUNT CPU MEMORY CONFIG_IN_IMAGE

image_tags() {
  { awsj ecr describe-images --repository-name "$SERVICE" 2>/dev/null || echo '{}'; } | python3 "$LIB" image-tags
}
tag_in_ecr() { image_tags | grep -qxF "$1"; }
find_service() { awsj apprunner list-services | python3 "$LIB" find-service "$SERVICE"; }
service_status() { awsj apprunner describe-service --service-arn "$1" | jget Service.Status; }
wait_while_busy() { # wait for an in-progress operation; print the final status
  local arn="$1" waited=0 status
  status="$(service_status "$arn")"
  while [ "$status" = OPERATION_IN_PROGRESS ]; do
    [ "$waited" -lt "$WAIT_SECONDS" ] || die "service still OPERATION_IN_PROGRESS after ${WAIT_SECONDS}s; re-run later"
    sleep "$POLL_SECONDS"
    waited=$((waited + POLL_SECONDS))
    status="$(service_status "$arn")"
  done
  echo "$status"
}
role_arn() { { awsj iam get-role --role-name "$1" 2>/dev/null || echo '{}'; } | jget Role.Arn; }

ARN="$(find_service)"
ACCESS_ROLE="$SERVICE-ecr-access"
INSTANCE_ROLE="$SERVICE-instance"

if [ "$MODE" = rollback ]; then
  [ -n "$ARN" ] || die "service $SERVICE does not exist; nothing to roll back" 2
  if [ -z "$TAG" ]; then
    PREV="$({ awsj ssm get-parameter --name "/$SERVICE/deploy/previous-image" 2>/dev/null || echo '{}'; } | jget Parameter.Value)"
    [ -n "$PREV" ] || die "no previous image recorded in /$SERVICE/deploy/previous-image; pass a tag: rollback TAG" 2
    TAG="${PREV##*:}"
  fi
  tag_in_ecr "$TAG" || die "image tag $TAG is not in ECR repository $SERVICE; cannot roll back to it" 2
fi
IMAGE="$REGISTRY/$SERVICE:$TAG"
export IMAGE
say "mode $MODE, account $ACCOUNT, region $REGION, image $IMAGE"

# ---------------------------------------------------------------- plan (read-only)
if [ "$MODE" = plan ]; then
  ACCESS_ROLE_ARN="$(role_arn "$ACCESS_ROLE")"
  INSTANCE_ROLE_ARN="$(role_arn "$INSTANCE_ROLE")"
  export ACCESS_ROLE_ARN="${ACCESS_ROLE_ARN:-arn:aws:iam::$ACCOUNT:role/$ACCESS_ROLE (to be created)}"
  export INSTANCE_ROLE_ARN="${INSTANCE_ROLE_ARN:-arn:aws:iam::$ACCOUNT:role/$INSTANCE_ROLE (to be created)}"
  python3 "$LIB" desired > "$TMP/desired.json"
  if [ -n "$ARN" ]; then
    awsj apprunner describe-service --service-arn "$ARN" | python3 "$LIB" current > "$TMP/current.json"
    say "service $SERVICE exists ($ARN); changes on apply:"
  else
    echo '{}' > "$TMP/current.json"
    say "service $SERVICE does not exist; apply will create it:"
  fi
  python3 "$LIB" diff "$TMP/current.json" "$TMP/desired.json"
  if tag_in_ecr "$TAG"; then say "image tag $TAG is already in ECR; apply will not rebuild"; else say "apply will build and push $IMAGE"; fi
  for name in "${SECRET_NAMES[@]}"; do
    [ -z "${!name:-}" ] || say "apply will write SSM SecureString /$SERVICE/$name (value not shown)"
  done
  say "plan only: nothing was changed"
  exit 0
fi

# ---------------------------------------------------------------- apply: image
if [ "$MODE" = apply ]; then
  if ! awsj ecr describe-repositories --repository-names "$SERVICE" >/dev/null 2>&1; then
    awsj ecr create-repository --repository-name "$SERVICE" --image-scanning-configuration scanOnPush=true \
      --image-tag-mutability IMMUTABLE >/dev/null
    say "created ECR repository $SERVICE"
  fi
  if tag_in_ecr "$TAG"; then
    say "image tag $TAG already in ECR; skipping build and push"
  else
    aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
    SDE="$(git -C "$ROOT" log -1 --format=%ct 2>/dev/null || echo 0)"
    docker build --provenance=false --build-arg SOURCE_DATE_EPOCH="$SDE" -t "$IMAGE" "$ROOT"
    docker push "$IMAGE"
  fi
fi

# ---------------------------------------------------------------- roles (idempotent)
ensure_role() { # name, trusted service, managed policy arn or "-"
  local doc="$TMP/trust-$1.json"
  if [ -z "$(role_arn "$1")" ]; then
    printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"%s"},"Action":"sts:AssumeRole"}]}' "$2" > "$doc"
    awsj iam create-role --role-name "$1" --assume-role-policy-document "file://$doc" >/dev/null
    CREATED_ROLE=1
  fi
  [ "$3" = "-" ] || awsj iam attach-role-policy --role-name "$1" --policy-arn "$3" >/dev/null
}
CREATED_ROLE=0
ensure_role "$ACCESS_ROLE" build.apprunner.amazonaws.com arn:aws:iam::aws:policy/service-role/AWSAppRunnerServicePolicyForECRAccess
ensure_role "$INSTANCE_ROLE" tasks.apprunner.amazonaws.com -
printf '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":["ssm:GetParameters","ssm:GetParameter"],"Resource":"arn:aws:ssm:%s:%s:parameter/%s/*"},{"Effect":"Allow","Action":"kms:Decrypt","Resource":"*","Condition":{"StringEquals":{"kms:ViaService":"ssm.%s.amazonaws.com"}}}]}' \
  "$REGION" "$ACCOUNT" "$SERVICE" "$REGION" > "$TMP/ssm-read.json"
awsj iam put-role-policy --role-name "$INSTANCE_ROLE" --policy-name ssm-read --policy-document "file://$TMP/ssm-read.json" >/dev/null
[ "$CREATED_ROLE" = 0 ] || sleep "${KHARNESS_IAM_SETTLE_SECONDS:-15}" # new IAM roles take a moment to be usable
ACCESS_ROLE_ARN="$(role_arn "$ACCESS_ROLE")"
INSTANCE_ROLE_ARN="$(role_arn "$INSTANCE_ROLE")"
{ [ -n "$ACCESS_ROLE_ARN" ] && [ -n "$INSTANCE_ROLE_ARN" ]; } || die "IAM roles could not be read back"
export ACCESS_ROLE_ARN INSTANCE_ROLE_ARN

# ---------------------------------------------------------------- secrets (values via 0600 files only)
for name in "${SECRET_NAMES[@]}"; do
  [ -n "${!name:-}" ] || continue
  python3 "$LIB" secret-input "$name" "$TMP/secret.json"
  awsj ssm put-parameter --cli-input-json "file://$TMP/secret.json" >/dev/null
  rm -f "$TMP/secret.json"
done

# ---------------------------------------------------------------- service
python3 "$LIB" desired > "$TMP/desired.json"
PREVIOUS_IMAGE=""
if [ -n "$ARN" ]; then
  STATUS="$(wait_while_busy "$ARN")"
  if [ "$STATUS" = CREATE_FAILED ]; then
    # A service whose creation failed cannot be updated; delete it and create it again.
    say "service $SERVICE is CREATE_FAILED; deleting it so it can be recreated"
    awsj apprunner delete-service --service-arn "$ARN" >/dev/null
    waited=0
    while [ -n "$(find_service)" ]; do
      [ "$waited" -lt "$WAIT_SECONDS" ] || die "service $SERVICE still being deleted after ${WAIT_SECONDS}s; re-run later"
      sleep "$POLL_SECONDS"
      waited=$((waited + POLL_SECONDS))
    done
    ARN=""
  else
    PREVIOUS_IMAGE="$(awsj apprunner describe-service --service-arn "$ARN" | jget Service.SourceConfiguration.ImageRepository.ImageIdentifier)"
  fi
fi
if [ -z "$ARN" ]; then
  python3 "$LIB" service-input create "$TMP/desired.json" "$TMP/service.json"
  ARN="$(awsj apprunner create-service --cli-input-json "file://$TMP/service.json" | jget Service.ServiceArn)"
  [ -n "$ARN" ] || die "create-service returned no service ARN"
  say "created service $ARN"
else
  ARN="$ARN" python3 "$LIB" service-input update "$TMP/desired.json" "$TMP/service.json"
  awsj apprunner update-service --cli-input-json "file://$TMP/service.json" >/dev/null
  if [ -n "$PREVIOUS_IMAGE" ] && [ "$PREVIOUS_IMAGE" != "$IMAGE" ]; then
    awsj ssm put-parameter --name "/$SERVICE/deploy/previous-image" --type String \
      --value "$PREVIOUS_IMAGE" --overwrite >/dev/null
    say "recorded previous image $PREVIOUS_IMAGE (undo with: $0 rollback)"
  fi
  say "updated service $ARN"
fi

# ---------------------------------------------------------------- wait, then gate on readiness
STATUS="$(wait_while_busy "$ARN")"
URL="https://$(awsj apprunner describe-service --service-arn "$ARN" | jget Service.ServiceUrl)"
say "status $STATUS, url $URL"
[ "$STATUS" = RUNNING ] || die "service did not reach RUNNING (status $STATUS); see the App Runner event log. Roll back with: $0 rollback"
GATE=/api/ready
[ "$HAVE_PROVIDER" = 1 ] || GATE=/api/health # no provider allowed: readiness is expected to be 503
ok=0
for _ in $(seq 1 "${KHARNESS_GATE_TRIES:-12}"); do
  if curl -fsS --max-time 10 "$URL$GATE" > "$TMP/gate.json"; then ok=1; break; fi
  sleep "$POLL_SECONDS"
done
[ "$ok" = 1 ] || die "post-deploy gate $URL$GATE failed; the service runs $IMAGE but is not ready. Roll back with: $0 rollback"
cat "$TMP/gate.json"; echo
say "deployed $IMAGE; $GATE passed"
[ -z "${GITHUB_OUTPUT:-}" ] || { echo "url=$URL"; echo "image=$IMAGE"; } >> "$GITHUB_OUTPUT"
