#!/usr/bin/env bash
# Turn automatic PR planning on or off for one registered repository.
set -euo pipefail
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
TABLE="${OPENCI_TF_PROJECT:-openci-tf}-settings"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) echo 'Usage: repo_set_auto_plan.sh --trigger-id ID --auto-plan on|off [--region REGION] [--table TABLE]'; exit 0 ;;
    --trigger-id) TRIGGER_ID="$2"; shift 2 ;;
    --auto-plan) AUTO_PLAN="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --table) TABLE="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done
for var in TRIGGER_ID AUTO_PLAN; do [[ -n "${!var:-}" ]] || { echo "Error: --${var,,} is required" | sed 's/_/-/g' >&2; exit 1; }; done
case "$AUTO_PLAN" in
  on) enabled=true ;;
  off) enabled=false ;;
  *) echo 'Error: --auto-plan must be on or off' >&2; exit 1 ;;
esac
aws dynamodb update-item \
  --region "$REGION" \
  --table-name "$TABLE" \
  --key "$(jq -nc --arg sk "$TRIGGER_ID" '{pk: {S: "repo"}, sk: {S: $sk}}')" \
  --update-expression "SET auto_plan = :val" \
  --condition-expression "attribute_exists(pk)" \
  --expression-attribute-values "{\":val\":{\"BOOL\":$enabled}}"
echo "Automatic PR planning is $AUTO_PLAN for trigger_id=$TRIGGER_ID"
