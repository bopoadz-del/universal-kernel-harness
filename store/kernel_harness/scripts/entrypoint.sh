#!/bin/sh
# The first start makes an empty company on the mounted volume; every start serves the one that is there.
set -eu
company="$KHARNESS_HOME/company"
if [ ! -f "$company/harness.json" ]; then
  : "${COMPANY_NAME:?set COMPANY_NAME for the first start}"
  : "${KHARNESS_ADMIN_TOKEN_SHA256:?set it to the sha256 of the first admin token}"
  set -- --name="$COMPANY_NAME" --admin-token-env=KHARNESS_ADMIN_TOKEN_SHA256
  if [ -n "${LOCAL_MODEL:-}${LOCAL_MODEL_URL:-}" ]; then
    # inside a container no address can be guessed: "localhost" is the container itself
    : "${LOCAL_MODEL:?set LOCAL_MODEL and LOCAL_MODEL_URL together}"
    : "${LOCAL_MODEL_URL:?set LOCAL_MODEL and LOCAL_MODEL_URL together}"
    set -- "$@" --local-model="$LOCAL_MODEL" --local-url="$LOCAL_MODEL_URL"
  fi
  # made beside its place and then moved there, so that a start cut short leaves no half company
  rm -rf "$KHARNESS_HOME/.new-company"
  kharness init "$@" "$KHARNESS_HOME/.new-company" >/dev/null
  mv -T "$KHARNESS_HOME/.new-company" "$company"  # never into a folder that is already there
fi
exec kharness serve --config "$company/harness.json" --host 0.0.0.0 --port "$PORT"
