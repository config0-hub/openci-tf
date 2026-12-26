#!/usr/bin/env bash
# Install the adjacent unmodified aws-execution-engine checkout without a justfile.
set -euo pipefail

ENGINE_ROOT="${1:?Usage: engine_install.sh <engine_repo_path>}"
PROJECT_PREFIX="${OPENCI_TF_PROJECT:-openci-tf}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
ACCT="$(aws sts get-caller-identity --query Account --output text)"
STATE_BUCKET="${PROJECT_PREFIX}-state-${ACCT}"
PACKAGE_BUCKET="${PROJECT_PREFIX}-package-${ACCT}"
DONE_BUCKET="${PROJECT_PREFIX}-done-${ACCT}"
ENGINE_ZIP_S3_KEY="engine/artifacts/engine.zip"
SOPS_AGE_LAYER_S3_KEY="engine/artifacts/sops-age-layer.zip"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENGINE_ROOT="$(cd "$ENGINE_ROOT" && pwd)"
# shellcheck source=scripts/engine_state_key.sh
source "${ROOT_DIR}/scripts/engine_state_key.sh"
# shellcheck source=scripts/account_bucket_exists.sh
source "${ROOT_DIR}/scripts/account_bucket_exists.sh"
ENGINE_BUCKET_PREFIX="$(engine_bucket_prefix "$PROJECT_PREFIX" "$ACCT")"

if [ ! -f "${ENGINE_ROOT}/scripts/build-release-zip.sh" ]; then
  echo "ERROR: engine checkout missing scripts/build-release-zip.sh: ${ENGINE_ROOT}" >&2
  exit 1
fi
if ! command -v tofu >/dev/null 2>&1; then
  echo "ERROR: tofu is required but not found in PATH" >&2
  exit 1
fi

(
  cd "$ENGINE_ROOT"
  bash scripts/build-release-zip.sh
  aws s3 cp dist/engine.zip "s3://${STATE_BUCKET}/${ENGINE_ZIP_S3_KEY}"
  aws s3 cp dist/sops-age-layer.zip "s3://${STATE_BUCKET}/${SOPS_AGE_LAYER_S3_KEY}"
)

KMS_KEY_ARN="$(aws kms describe-key --key-id "alias/${PROJECT_PREFIX}-foundation" --query KeyMetadata.Arn --output text)"
[[ "$KMS_KEY_ARN" == arn:*:kms:*:*:key/* ]] || {
  echo "ERROR: foundation KMS alias did not resolve to a key ARN" >&2
  exit 1
}

export PROJECT_PREFIX
export ENGINE_ZIP_S3_BUCKET="$STATE_BUCKET"
export ENGINE_ZIP_S3_KEY
export SOPS_AGE_LAYER_S3_KEY
export KMS_KEY_ARN
export AWS_REGION="$REGION"
export ADDITIONAL_PACKAGE_BUCKET_ARNS_JSON="[\"arn:aws:s3:::${PACKAGE_BUCKET}\"]"
export ADDITIONAL_RESULT_BUCKET_ARNS_JSON="[\"arn:aws:s3:::${DONE_BUCKET}\"]"

ECR_DIR="${ENGINE_ROOT}/infra/01-ecr"
DEPLOY_DIR="${ENGINE_ROOT}/infra/02-deploy"
ECR_CANONICAL_STATE_KEY="engine-ecr/terraform.tfstate"

echo "applying engine infra/01-ecr (state key ${ECR_CANONICAL_STATE_KEY})"
"${ROOT_DIR}/scripts/generate_backend.sh" "$STATE_BUCKET" engine-ecr "$REGION" "$ECR_DIR"
(
  cd "$ECR_DIR"
  cat >terraform.tfvars <<EOF
aws_region = "${REGION}"
EOF
  tofu init -reconfigure -input=false -backend-config=use_lockfile=true
  tofu apply -input=false -auto-approve
)

ENGINE_SHORT_SHA="$(git -C "$ENGINE_ROOT" rev-parse --short=7 HEAD)"
if [ ! -x "${ENGINE_ROOT}/scripts/mirror-image.sh" ]; then
  echo "ERROR: engine checkout missing scripts/mirror-image.sh: ${ENGINE_ROOT}" >&2
  exit 1
fi
bash "${ENGINE_ROOT}/scripts/mirror-image.sh" "$ENGINE_SHORT_SHA"

ECR_REPOSITORY_URL="$(tofu -chdir="$ECR_DIR" output -raw repository_url)"
[[ "$ECR_REPOSITORY_URL" == *".amazonaws.com/"* ]] || {
  echo "ERROR: infra/01-ecr produced an invalid repository_url output" >&2
  exit 1
}
export ENGINE_IMAGE_URI="${ECR_REPOSITORY_URL}:${ENGINE_SHORT_SHA}"

state_key_choice="$(engine_state_key_choice "$STATE_BUCKET")"
if [ "$state_key_choice" = legacy ]; then
  echo "migrating legacy engine Terraform state to ${CANONICAL_STATE_KEY}"
  "${ROOT_DIR}/scripts/generate_backend.sh" "$STATE_BUCKET" engine-02-deploy "$REGION" "$DEPLOY_DIR"
  terraform -chdir="$DEPLOY_DIR" init -reconfigure -input=false -backend-config=use_lockfile=true
  "${ROOT_DIR}/scripts/generate_backend.sh" "$STATE_BUCKET" engine "$REGION" "$DEPLOY_DIR"
  terraform -chdir="$DEPLOY_DIR" init -migrate-state -force-copy -input=false -backend-config=use_lockfile=true
  migrated_resources="$(terraform -chdir="$DEPLOY_DIR" state list)"
  [ -n "$migrated_resources" ] || {
    echo "ERROR: migrated canonical engine state is empty; preserving legacy state" >&2
    exit 1
  }
  aws s3api delete-object --bucket "$STATE_BUCKET" --key "$LEGACY_STATE_KEY" >/dev/null
elif [ "$state_key_choice" = ambiguous ]; then
  echo "ERROR: both canonical and legacy engine state objects exist; refusing an ambiguous migration" >&2
  exit 1
else
  "${ROOT_DIR}/scripts/generate_backend.sh" "$STATE_BUCKET" engine "$REGION" "$DEPLOY_DIR"
  terraform -chdir="$DEPLOY_DIR" init -reconfigure -input=false -backend-config=use_lockfile=true
fi
(
  cd "$DEPLOY_DIR"
  "${ENGINE_ROOT}/scripts/generate_tfvars.sh"
  cat >>terraform.tfvars <<EOF
engine_image_uri                 = "${ENGINE_IMAGE_URI}"
EOF
  if [ "$ENGINE_BUCKET_PREFIX" != "$PROJECT_PREFIX" ]; then
    printf 'bucket_prefix = "%s"\n' "$ENGINE_BUCKET_PREFIX" >>terraform.tfvars
  fi
  terraform apply -input=false -auto-approve
)
"${ROOT_DIR}/scripts/upload_source.sh" "$STATE_BUCKET" engine "$ENGINE_ROOT" infra/02-deploy

echo "engine install complete (project_prefix=${PROJECT_PREFIX})"
