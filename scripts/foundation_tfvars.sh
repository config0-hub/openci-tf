#!/usr/bin/env bash
set -euo pipefail

# Write infra/foundation/terraform.tfvars from the install settings in SSM.
# The foundation and foundation-destroy recipes both call this script, so apply
# and destroy run with the same inputs.
#
# Usage: foundation_tfvars.sh <region> <project>

REGION="${1:?Usage: foundation_tfvars.sh <region> <project>}"
PROJECT="${2:?Usage: foundation_tfvars.sh <region> <project>}"

# The JSON holds the secrets of the namespace too, so jq gets it on stdin only.
SETTINGS="$(./scripts/ssm_config.sh get-all)"

setting() { # <key> <default>
  printf '%s' "$SETTINGS" |
    jq -r --arg key "$1" --arg default "$2" 'if has($key) then .[$key] else $default end'
}

TMP_LIFECYCLE_DAYS="$(setting tmp_lifecycle_days 3)"
PACKAGE_LIFECYCLE_DAYS="$(setting package_lifecycle_days 30)"
DONE_LIFECYCLE_DAYS="$(setting done_lifecycle_days 365)"
PLAN_RETENTION_DAYS="$(setting plan_retention_days 1)"

./scripts/write_tfvars.sh infra/foundation \
  "aws_region=${REGION}" \
  "name_prefix=${PROJECT}" \
  "tmp_lifecycle_days=${TMP_LIFECYCLE_DAYS}" \
  "package_lifecycle_days=${PACKAGE_LIFECYCLE_DAYS}" \
  "done_expiration_days=${DONE_LIFECYCLE_DAYS}" \
  "plan_retention_days=${PLAN_RETENTION_DAYS}"
