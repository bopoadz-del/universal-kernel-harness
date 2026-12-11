#!/usr/bin/env bash
# Deploy the harness to AWS ECS Fargate with CloudFormation (deploy/cloudformation.yaml): one task behind an
# application load balancer, state on EFS, logs in CloudWatch, secrets in SSM Parameter Store.
#
# Usage:
#   scripts/deploy_aws.sh validate         check tools, config, secrets and the template; touch nothing in AWS
#   scripts/deploy_aws.sh plan             create a change set, print it (Replace/Remove marked DESTRUCTIVE),
#                                          then delete it; change nothing
#   scripts/deploy_aws.sh apply            push the image, deploy it by digest, wait, then gate on /api/ready
#   scripts/deploy_aws.sh rollback [TAG]   redeploy the previous image (recorded in SSM) or the image TAG in ECR
#
# State: AWS itself. The stack, ECS cluster and service, ECR repository and SSM prefix are all named
# $KHARNESS_STACK. Secrets are SSM SecureString parameters /$KHARNESS_STACK/<NAME>; the image the service runs
# and the one it ran before are recorded in /$KHARNESS_STACK/deploy/current-image and .../previous-image.
#
# Image (apply): images are always deployed as repository@sha256:digest, never by a mutable tag.
#   KHARNESS_IMAGE_ARCHIVE   a `docker save` archive to load and push (CI: the image the image job built and
#                            checked); KHARNESS_EXPECT_IMAGE_ID, if set, must equal the loaded image's id
#   KHARNESS_LOCAL_IMAGE     an image already in the local docker to push
#   neither                  build here with the same reproducible flags as CI
#   The ECR tag is IMAGE_TAG (default: 12-character git sha). Tags are immutable: a tag already in ECR is not
#   pushed again; its digest is deployed.
#
# Environment:
#   AWS_REGION (or AWS_DEFAULT_REGION)       required
#   KHARNESS_ADMIN_TOKEN_SHA256              required except for rollback; 64 hex characters (`kharness token`)
#   ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY   at least one, unless KHARNESS_ALLOW_NO_PROVIDER=1
#                                            (then the load balancer and the gate check /api/health instead)
#   KHARNESS_STACK (kernel-harness), KHARNESS_CPU (1024), KHARNESS_MEMORY (2048),
#   KHARNESS_VPC_ID + KHARNESS_SUBNET_IDS (two comma-separated public subnets in two zones; default: the
#     default VPC and its default subnets), KHARNESS_CERTIFICATE_ARN + KHARNESS_DOMAIN_NAME (HTTPS; both or
#     neither), KHARNESS_CONFIG_FILE (deploy/harness.json, validated locally), KHARNESS_ALLOW_DESTRUCTIVE=1
#     (let apply replace or remove the state file system or log group), KHARNESS_WAIT_SECONDS (1800)
#
# Secret values are never put on a command line: each goes to `aws ssm put-parameter` through a 0600 temp
# file (--cli-input-json file://...) in a 0700 temp dir that is removed on exit.
#
# Re-running is safe and resumes: every step checks what exists first (repository, image tag, stack state,
# leftover change sets), waits for an operation already in progress, and an empty change set is a no-op.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LIB="$ROOT/scripts/deploy_lib.py"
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
WAIT_SECONDS="${KHARNESS_WAIT_SECONDS:-1800}"
POLL_SECONDS="${KHARNESS_POLL_SECONDS:-10}"
SECRET_NAMES=(KHARNESS_ADMIN_TOKEN_SHA256 ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY)
CS_PREFIX="kharness-"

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
[[ "$STACK" =~ ^[A-Za-z][A-Za-z0-9-]{2,31}$ ]] \
  || die "KHARNESS_STACK '$STACK' is not a valid stack name (a letter, then 3-32 letters, digits or hyphens)" 2
[ -f "$TEMPLATE" ] || die "template $TEMPLATE not found" 2
TAG_RE='^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$'
HAVE_PROVIDER=0
for name in ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY; do
  [ -z "${!name:-}" ] || HAVE_PROVIDER=1
done
if [ "$MODE" != rollback ]; then
  [ -n "${KHARNESS_ADMIN_TOKEN_SHA256:-}" ] || die "set KHARNESS_ADMIN_TOKEN_SHA256 (run: kharness token)" 2
  [[ "$KHARNESS_ADMIN_TOKEN_SHA256" =~ ^[0-9a-f]{64}$ ]] \
    || die "KHARNESS_ADMIN_TOKEN_SHA256 must be 64 lower-case hex characters (a sha256), not the token itself" 2
  if [ "$HAVE_PROVIDER" = 0 ] && [ "${KHARNESS_ALLOW_NO_PROVIDER:-0}" != 1 ]; then
    die "no provider key set (ANTHROPIC_API_KEY, OPENAI_API_KEY or GEMINI_API_KEY); set KHARNESS_ALLOW_NO_PROVIDER=1 to deploy a service that cannot answer" 2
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
  fi
  [[ "$CPU" =~ ^(512|1024|2048|4096)$ ]] || die "KHARNESS_CPU must be 512, 1024, 2048 or 4096" 2
  [[ "$MEMORY" =~ ^(1024|2048|3072|4096|8192)$ ]] || die "KHARNESS_MEMORY must be 1024, 2048, 3072, 4096 or 8192" 2
  TAG="${IMAGE_TAG:-$(git -C "$ROOT" rev-parse --short=12 HEAD 2>/dev/null || true)}"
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

describe_stack() { awsj cloudformation describe-stacks --stack-name "$STACK" 2>/dev/null || echo '{}'; }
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
  awsj cloudformation describe-change-set --stack-name "$STACK" --change-set-name "$CS" \
    | python3 "$LIB" changes || rc=$?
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

# ---------------------------------------------------------------- plan (read-only: the change set is deleted)
if [ "$MODE" = plan ]; then
  if [ "$CS_TYPE" = RECREATE ]; then
    say "stack $STACK is $STATUS (its creation failed); apply will delete it and create it again (the state file system is retained)"
    say "plan only: nothing was changed"
    exit 0
  fi
  discover_network
  DIGEST="$(digest_for_tag "$TAG")"
  if [ -n "$DIGEST" ]; then
    IMAGE_REF="$REPO_URI@$DIGEST"
    say "image tag $TAG is already in ECR; apply deploys $IMAGE_REF"
  elif [ -n "$OLD_IMAGE" ]; then
    IMAGE_REF="$OLD_IMAGE"
    say "apply will push $REPO_URI:$TAG and deploy it by digest (a new task definition); the changes below are the rest"
  else
    IMAGE_REF="$REPO_URI:$TAG"
    say "apply will push $REPO_URI:$TAG and deploy it by digest"
  fi
  export IMAGE_REF STACK CPU MEMORY CONFIG_IN_IMAGE HEALTH_PATH CERTIFICATE_ARN DOMAIN_NAME
  python3 "$LIB" params "$TMP/params.json"
  if [ "$CS_TYPE" = CREATE ]; then say "stack $STACK does not exist; apply will create it:"; else say "stack $STACK exists; changes on apply:"; fi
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
  export IMAGE_REF
  describe_stack | python3 "$LIB" reuse-params "$TMP/params.json"
  HEALTH_PATH="$(describe_stack | python3 "$LIB" param HealthCheckPath)"
  HEALTH_PATH="${HEALTH_PATH:-/api/ready}"
  DOMAIN_NAME="$(describe_stack | python3 "$LIB" param DomainName)"
  say "rolling back from $OLD_IMAGE to $IMAGE_REF"
fi

# ---------------------------------------------------------------- apply: image, pushed and deployed by digest
if [ "$MODE" = apply ]; then
  discover_network
  if ! awsj ecr describe-repositories --repository-names "$STACK" >/dev/null 2>&1; then
    awsj ecr create-repository --repository-name "$STACK" --image-scanning-configuration scanOnPush=true \
      --image-tag-mutability IMMUTABLE >/dev/null
    say "created ECR repository $STACK"
  fi
  DIGEST="$(digest_for_tag "$TAG")"
  if [ -n "$DIGEST" ]; then
    say "image tag $TAG already in ECR (tags are immutable); deploying its digest, nothing pushed"
  else
    if [ -n "${KHARNESS_IMAGE_ARCHIVE:-}" ]; then
      [ -f "$KHARNESS_IMAGE_ARCHIVE" ] || die "image archive $KHARNESS_IMAGE_ARCHIVE not found" 2
      LOCAL_IMAGE="$(docker load -i "$KHARNESS_IMAGE_ARCHIVE" | sed -n 's/^Loaded image\( ID\)\{0,1\}: //p' | tail -1)"
      [ -n "$LOCAL_IMAGE" ] || die "docker load printed no image name for $KHARNESS_IMAGE_ARCHIVE"
    elif [ -n "${KHARNESS_LOCAL_IMAGE:-}" ]; then
      LOCAL_IMAGE="$KHARNESS_LOCAL_IMAGE"
    else
      docker buildx version >/dev/null 2>&1 || die "docker buildx is needed to build the image reproducibly" 2
      LOCAL_IMAGE="kharness-deploy:$TAG"
      SDE="$(git -C "$ROOT" log -1 --format=%ct 2>/dev/null || echo 0)"
      docker buildx build --provenance=false --sbom=false --build-arg SOURCE_DATE_EPOCH="$SDE" \
        --output "type=docker,name=$LOCAL_IMAGE,rewrite-timestamp=true" "$ROOT"
    fi
    IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$LOCAL_IMAGE")"
    if [ -n "${KHARNESS_EXPECT_IMAGE_ID:-}" ] && [ "$IMAGE_ID" != "$KHARNESS_EXPECT_IMAGE_ID" ]; then
      die "image $LOCAL_IMAGE is $IMAGE_ID, not the verified image $KHARNESS_EXPECT_IMAGE_ID; refusing to push it"
    fi
    python3 "$ROOT/scripts/check_image.py" --image "$LOCAL_IMAGE" || die "image $LOCAL_IMAGE failed the image checks"
    aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
    docker tag "$LOCAL_IMAGE" "$REPO_URI:$TAG"
    docker push "$REPO_URI:$TAG"
    DIGEST="$(digest_for_tag "$TAG")"
    [ -n "$DIGEST" ] || die "pushed $REPO_URI:$TAG but ECR reports no digest for it"
    say "pushed image $IMAGE_ID as $REPO_URI:$TAG ($DIGEST)"
  fi
  IMAGE_REF="$REPO_URI@$DIGEST"
  export IMAGE_REF STACK CPU MEMORY CONFIG_IN_IMAGE HEALTH_PATH CERTIFICATE_ARN DOMAIN_NAME

  # secrets (values via 0600 files only), before the task that reads them starts
  for name in "${SECRET_NAMES[@]}"; do
    [ -n "${!name:-}" ] || continue
    python3 "$LIB" secret-input "$name" "$TMP/secret.json"
    awsj ssm put-parameter --cli-input-json "file://$TMP/secret.json" >/dev/null
    rm -f "$TMP/secret.json"
  done
  python3 "$LIB" params "$TMP/params.json"

  if [ "$CS_TYPE" = RECREATE ]; then
    say "stack $STACK is $STATUS (its creation failed); deleting it so it can be created again"
    awsj cloudformation delete-stack --stack-name "$STACK" >/dev/null
    aws cloudformation wait stack-delete-complete --stack-name "$STACK" || die "stack $STACK could not be deleted"
    CS_TYPE=CREATE
  fi
fi

# ---------------------------------------------------------------- apply / rollback: change set, execute, wait
[[ "$IMAGE_REF" == *@sha256:* ]] || die "refusing to deploy $IMAGE_REF: not a digest reference"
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
