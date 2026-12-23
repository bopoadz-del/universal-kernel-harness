#!/bin/sh
# The first start makes an empty company on the mounted volume; every start serves the one that is there.
set -eu
company="$KHARNESS_HOME/company"
config="$company/harness.json"
if [ ! -f "$config" ]; then
  : "${COMPANY_NAME:?set COMPANY_NAME for the first start}"
  : "${KHARNESS_ADMIN_TOKEN_SHA256:?set KHARNESS_ADMIN_TOKEN_SHA256 (kharness token prints a token and its hash)}"
  set -- "$company" --name "$COMPANY_NAME" --admin-token-env KHARNESS_ADMIN_TOKEN_SHA256
  [ -z "${LOCAL_MODEL:-}" ] || set -- "$@" --local-model "$LOCAL_MODEL"
  [ -z "${LOCAL_MODEL_URL:-}" ] || set -- "$@" --local-url "$LOCAL_MODEL_URL"
  kharness init "$@"
fi
exec kharness serve --config "$config" --host 0.0.0.0 --port "$PORT"
