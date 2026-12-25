#!/usr/bin/env bash
set -euo pipefail

# Write infra/deploy/terraform.tfvars from the install settings in SSM.
# The deploy and deploy-destroy recipes both call this script, so apply and
# destroy run with the same inputs. deploy passes --require-target-accounts:
# it stops when target_account_ids is unset, where deploy-destroy uses [].
#
# Usage: deploy_tfvars.sh <region> [--require-target-accounts]

REGION="${1:?Usage: deploy_tfvars.sh <region> [--require-target-accounts]}"

# The JSON holds the secrets of the namespace too, so jq gets it on stdin only.
SETTINGS="$(./scripts/ssm_config.sh get-all)"

setting() { # <key> <default>
  printf '%s' "$SETTINGS" |
    jq -r --arg key "$1" --arg default "$2" 'if has($key) then .[$key] else $default end'
}

if [ "${2:-}" = --require-target-accounts ] &&
  ! printf '%s' "$SETTINGS" | jq -e 'has("target_account_ids")' >/dev/null; then
  echo "ERROR: set target accounts first: just config set target_account_ids '[\"123456789012\"]'" >&2
  exit 1
fi
TARGET_ACCOUNT_IDS="$(setting target_account_ids '[]')"
IMAGE_TAG="$(./scripts/image_tag.sh)"
RUN_HISTORY_RETENTION_DAYS="$(setting run_history_retention_days 90)"
RUN_FOLDER_MAX_CONCURRENCY="$(setting run_folder_max_concurrency 40)"
TMP_LIFECYCLE_DAYS="$(setting tmp_lifecycle_days 3)"
PACKAGE_LIFECYCLE_DAYS="$(setting package_lifecycle_days 30)"
DONE_LIFECYCLE_DAYS="$(setting done_lifecycle_days 365)"
PLAN_RETENTION_DAYS="$(setting plan_retention_days 1)"
API_CALLER_POLICY_JSON="$(setting api_caller_policy_json '{}')"
ENABLE_APPLY="$(setting enable_apply false)"
AWS_CONSOLE_START_URL="$(setting aws_console_start_url '')"
AWS_CONSOLE_ROLE_NAME="$(setting aws_console_role_name '')"

./scripts/write_tfvars.sh infra/deploy \
  "aws_region=${REGION}" \
  "image_tag=${IMAGE_TAG}" \
  "target_account_ids=${TARGET_ACCOUNT_IDS}" \
  "run_history_retention_days=${RUN_HISTORY_RETENTION_DAYS}" \
  "run_folder_max_concurrency=${RUN_FOLDER_MAX_CONCURRENCY}" \
  "tmp_lifecycle_days=${TMP_LIFECYCLE_DAYS}" \
  "package_lifecycle_days=${PACKAGE_LIFECYCLE_DAYS}" \
  "done_lifecycle_days=${DONE_LIFECYCLE_DAYS}" \
  "plan_retention_days=${PLAN_RETENTION_DAYS}" \
  "api_caller_policy_json=${API_CALLER_POLICY_JSON}" \
  "enable_apply=${ENABLE_APPLY}" \
  "aws_console_start_url=${AWS_CONSOLE_START_URL}" \
  "aws_console_role_name=${AWS_CONSOLE_ROLE_NAME}"
