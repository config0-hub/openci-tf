#!/usr/bin/env bash
# Move the stored GitHub control credentials and webhook secrets of registered
# repositories to the foundation KMS key. Safe to repeat. Prints no secret.
#
# Usage: protect_controller_secrets.sh [--region REGION] [--table TABLE]
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROJECT="${OPENCI_TF_PROJECT:-openci-tf}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
TABLE="${PROJECT}-settings"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) sed -n '2,5p' "$0"; exit 0 ;;
    --region) REGION="$2"; shift 2 ;;
    --table) TABLE="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

# shellcheck source=scripts/controller_key.sh
source "${ROOT}/scripts/controller_key.sh"
key_id="$(controller_key_id "$PROJECT" "$REGION")"
[[ -n "$key_id" ]] || { echo "ERROR: install the foundation and deploy first" >&2; exit 1; }
key_names="$(aws kms describe-key --region "$REGION" --key-id "$key_id" --output json |
  jq -c --arg alias "$key_id" '[$alias, .KeyMetadata.KeyId, .KeyMetadata.Arn]')"

# Every executor role in this account must already refuse these parameters.
for kind in readonly poweruser local remote; do
  role="${PROJECT}-executor-${kind}"
  if policy="$(aws iam get-role-policy --role-name "$role" --policy-name "${role}-policy" --output json 2>&1)"; then
    grep -q 'DenyControllerParameterDecrypt' <<<"$policy" || {
      echo "ERROR: role ${role} predates this protection. Update it first, see docs/EXECUTOR_ROLES.md." >&2
      exit 1
    }
  elif ! grep -q 'NoSuchEntity' <<<"$policy"; then
    printf 'ERROR: could not read the policy of %s:\n%s\n' "$role" "$policy" >&2
    exit 1
  fi
done

rows="$(aws dynamodb query --region "$REGION" --table-name "$TABLE" --consistent-read \
  --key-condition-expression 'pk = :pk' --expression-attribute-values '{":pk":{"S":"repo"}}' \
  --projection-expression 'webhook_secret_ssm, ssm_openci_tf_github_token' --output json)"
mapfile -t names < <(jq -r '[.Items[] | .webhook_secret_ssm.S, .ssm_openci_tf_github_token.S | select(. != null and . != "")] | unique[]' <<<"$rows")
[[ ${#names[@]} -gt 0 ]] || { echo "no registered repository in ${TABLE}"; exit 0; }

# The webhook role can decrypt under these paths only, so check all before changing one.
for name in "${names[@]}"; do
  case "$name" in
    /openci-tf/clone-token/*|"/openci-tf/install/${PROJECT}/"*|/openci-tf/webhook/*) ;;
    *)
      echo "ERROR: ${name} is outside the controller's paths. Store it at /openci-tf/install/${PROJECT}/webhook_secret and register the repository again." >&2
      exit 1
      ;;
  esac
done

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for name in "${names[@]}"; do
  metadata="$(aws ssm describe-parameters --region "$REGION" \
    --parameter-filters "Key=Name,Option=Equals,Values=${name}" --output json | jq -c '.Parameters[0] // empty')"
  [[ -n "$metadata" ]] || { echo "ERROR: ${name} does not exist" >&2; exit 1; }
  [[ "$(jq -r .Type <<<"$metadata")" == SecureString ]] || {
    echo "ERROR: ${name} is not a SecureString. Delete it and store the value again." >&2
    exit 1
  }
  if jq -e --argjson keys "$key_names" '.KeyId as $key | $keys | index($key) != null' <<<"$metadata" >/dev/null; then
    echo "already protected ${name}"
    continue
  fi
  aws ssm get-parameter --region "$REGION" --name "$name" --with-decryption --output json >"$work/current.json"
  jq --arg key "$key_id" --argjson metadata "$metadata" \
    '{Name: .Parameter.Name, Value: .Parameter.Value, Type: "SecureString", Tier: ($metadata.Tier // "Standard"), KeyId: $key, Overwrite: true}' \
    "$work/current.json" >"$work/request.json"
  read_version="$(jq -r .Parameter.Version "$work/current.json")"
  written_version="$(aws ssm put-parameter --region "$REGION" --cli-input-json "file://${work}/request.json" --output json | jq -r .Version)"
  if [[ "$written_version" != "$((read_version + 1))" ]]; then
    echo "ERROR: ${name} changed while it was being moved. Store its newest value again." >&2
    exit 1
  fi
  echo "protected ${name}"
done
echo "Older versions keep their old key. Replace each credential once, see docs/GITHUB_TOKEN.md#move-an-existing-install."
