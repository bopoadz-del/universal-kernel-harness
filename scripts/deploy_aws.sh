#!/usr/bin/env bash
# Build the harness image, push it to ECR and run it on AWS App Runner.
# Needs: aws CLI v2 and docker, AWS credentials allowed to use ECR, App Runner, IAM and SSM.
# Secrets are read from the environment and stored as SSM SecureString parameters,
# never as plain App Runner variables:
#   KHARNESS_ADMIN_TOKEN_SHA256 (required; from `kharness token`)
#   ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY (each optional; at least one for live answers)
set -euo pipefail

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
SERVICE="${KHARNESS_SERVICE:-kernel-harness}"
CONFIG_IN_IMAGE="${KHARNESS_CONFIG_IN_IMAGE:-/app/deploy/harness.json}"
CPU="${KHARNESS_CPU:-1 vCPU}"
MEMORY="${KHARNESS_MEMORY:-2 GB}"
TAG="${IMAGE_TAG:-$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)}"
SECRET_NAMES=(KHARNESS_ADMIN_TOKEN_SHA256 ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY)

[ -n "$REGION" ] || { echo "set AWS_REGION"; exit 2; }
[ -n "${KHARNESS_ADMIN_TOKEN_SHA256:-}" ] || { echo "set KHARNESS_ADMIN_TOKEN_SHA256 (run: kharness token)"; exit 2; }
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
IMAGE="$REGISTRY/$SERVICE:$TAG"
echo "account $ACCOUNT, region $REGION, image $IMAGE"

# 1. image
aws ecr describe-repositories --repository-names "$SERVICE" >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$SERVICE" --image-scanning-configuration scanOnPush=true >/dev/null
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
docker build -t "$IMAGE" "$(dirname "$0")/.."
docker push "$IMAGE"

# 2. roles: one lets App Runner pull from ECR, one lets the running service read its SSM secrets
ensure_role() { # name, trust service, managed policy arn or "-"
  if ! aws iam get-role --role-name "$1" >/dev/null 2>&1; then
    aws iam create-role --role-name "$1" --assume-role-policy-document \
      "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Principal\":{\"Service\":\"$2\"},\"Action\":\"sts:AssumeRole\"}]}" >/dev/null
    CREATED_ROLE=1
  fi
  [ "$3" = "-" ] || aws iam attach-role-policy --role-name "$1" --policy-arn "$3"
}
CREATED_ROLE=0
ensure_role "$SERVICE-ecr-access" build.apprunner.amazonaws.com arn:aws:iam::aws:policy/service-role/AWSAppRunnerServicePolicyForECRAccess
ensure_role "$SERVICE-instance" tasks.apprunner.amazonaws.com -
aws iam put-role-policy --role-name "$SERVICE-instance" --policy-name ssm-read --policy-document \
  "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":[\"ssm:GetParameters\",\"ssm:GetParameter\"],\"Resource\":\"arn:aws:ssm:$REGION:$ACCOUNT:parameter/$SERVICE/*\"},{\"Effect\":\"Allow\",\"Action\":\"kms:Decrypt\",\"Resource\":\"*\",\"Condition\":{\"StringEquals\":{\"kms:ViaService\":\"ssm.$REGION.amazonaws.com\"}}}]}"
[ "$CREATED_ROLE" = 0 ] || sleep 15  # new IAM roles take a moment to be usable
ACCESS_ROLE_ARN="$(aws iam get-role --role-name "$SERVICE-ecr-access" --query Role.Arn --output text)"
INSTANCE_ROLE_ARN="$(aws iam get-role --role-name "$SERVICE-instance" --query Role.Arn --output text)"

# 3. secrets into SSM, referenced by the service
SECRETS_JSON="{"
sep=""
for name in "${SECRET_NAMES[@]}"; do
  value="${!name:-}"
  [ -n "$value" ] || continue
  aws ssm put-parameter --name "/$SERVICE/$name" --type SecureString --value "$value" --overwrite >/dev/null
  SECRETS_JSON+="$sep\"$name\":\"arn:aws:ssm:$REGION:$ACCOUNT:parameter/$SERVICE/$name\""
  sep=","
done
SECRETS_JSON+="}"

SOURCE_CONFIG="$(cat <<JSON
{"AuthenticationConfiguration":{"AccessRoleArn":"$ACCESS_ROLE_ARN"},"AutoDeploymentsEnabled":false,
 "ImageRepository":{"ImageIdentifier":"$IMAGE","ImageRepositoryType":"ECR",
  "ImageConfiguration":{"Port":"8080","RuntimeEnvironmentVariables":{"KHARNESS_CONFIG":"$CONFIG_IN_IMAGE"},
   "RuntimeEnvironmentSecrets":$SECRETS_JSON}}}
JSON
)"
INSTANCE_CONFIG="{\"Cpu\":\"$CPU\",\"Memory\":\"$MEMORY\",\"InstanceRoleArn\":\"$INSTANCE_ROLE_ARN\"}"
HEALTH='{"Protocol":"HTTP","Path":"/api/health","Interval":10,"Timeout":5,"HealthyThreshold":1,"UnhealthyThreshold":5}'

# 4. create or update the service
ARN="$(aws apprunner list-services --query "ServiceSummaryList[?ServiceName=='$SERVICE'].ServiceArn | [0]" --output text)"
if [ "$ARN" = "None" ] || [ -z "$ARN" ]; then
  ARN="$(aws apprunner create-service --service-name "$SERVICE" --source-configuration "$SOURCE_CONFIG" \
    --instance-configuration "$INSTANCE_CONFIG" --health-check-configuration "$HEALTH" \
    --query Service.ServiceArn --output text)"
else
  aws apprunner update-service --service-arn "$ARN" --source-configuration "$SOURCE_CONFIG" \
    --instance-configuration "$INSTANCE_CONFIG" --health-check-configuration "$HEALTH" >/dev/null
fi

# 5. wait until it runs, then check health
for _ in $(seq 1 90); do
  STATUS="$(aws apprunner describe-service --service-arn "$ARN" --query Service.Status --output text)"
  [ "$STATUS" = "OPERATION_IN_PROGRESS" ] || break
  sleep 10
done
URL="https://$(aws apprunner describe-service --service-arn "$ARN" --query Service.ServiceUrl --output text)"
echo "status $STATUS, url $URL"
[ "$STATUS" = "RUNNING" ] || { echo "service did not reach RUNNING"; exit 1; }
curl -fsS "$URL/api/health"
echo
[ -z "${GITHUB_OUTPUT:-}" ] || echo "url=$URL" >> "$GITHUB_OUTPUT"
