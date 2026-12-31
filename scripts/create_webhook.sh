#!/usr/bin/env bash
# Create a GitHub repository webhook without placing its secret on the command line.
set -euo pipefail
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) echo 'Usage: create_webhook.sh --repo ORG/REPO --webhook-url URL --secret-ssm PATH --github-token-ssm PATH [--region REGION]'; exit 0 ;;
    --repo) REPO="$2"; shift 2 ;; --webhook-url) WEBHOOK_URL="$2"; shift 2 ;;
    --secret-ssm) SECRET_SSM="$2"; shift 2 ;; --github-token-ssm) TOKEN_SSM="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;; *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done
for var in REPO WEBHOOK_URL SECRET_SSM TOKEN_SSM; do [[ -n "${!var:-}" ]] || { echo "Error: --${var,,} is required" | sed 's/_/-/g'; exit 1; }; done
secret=$(aws ssm get-parameter --with-decryption --name "$SECRET_SSM" --region "$REGION" --query 'Parameter.Value' --output text)
credential=$(aws ssm get-parameter --with-decryption --name "$TOKEN_SSM" --region "$REGION" --query 'Parameter.Value' --output text)
# printf is a shell builtin, so both secrets reach the helper on stdin and in no argument list.
printf '%s\0%s' "$secret" "$credential" \
  | python3 -m src.platform.github.app_auth --repo "$REPO" --webhook-url "$WEBHOOK_URL"
