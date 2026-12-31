#!/usr/bin/env bash
# Store a user-owned GitHub App credential for one repository in an SSM SecureString.
set -euo pipefail
umask 077

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"

usage() {
  cat <<'USAGE'
Usage: install_github_app.sh --repo ORG/REPO --app-id ID --installation-id ID --private-key-file FILE.pem [--region REGION]

Writes the GitHub App credential to /openci-tf/clone-token/<ORG-REPO-control> as a
SecureString. It takes the place of a personal access token stored there. The private
key is read from FILE and is never an argument or printed.
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --repo) REPO="$2"; shift 2 ;;
    --app-id) APP_ID="$2"; shift 2 ;;
    --installation-id) INSTALLATION_ID="$2"; shift 2 ;;
    --private-key-file) PRIVATE_KEY_FILE="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; usage >&2; exit 1 ;;
  esac
done
for var in REPO APP_ID INSTALLATION_ID PRIVATE_KEY_FILE; do
  [[ -n "${!var:-}" ]] || { echo "ERROR: --${var,,} is required" | sed 's/_/-/g' >&2; exit 1; }
done
[[ -r "$PRIVATE_KEY_FILE" ]] || { echo "ERROR: private key file is not readable" >&2; exit 1; }

credential_file="$(mktemp)"
trap 'rm -f "$credential_file"' EXIT
jq -nc --arg app_id "$APP_ID" --arg installation_id "$INSTALLATION_ID" --arg repository "$REPO" \
  --rawfile private_key "$PRIVATE_KEY_FILE" '$ARGS.named' >"$credential_file"

# Prove the values parse and the key signs before replacing a working credential.
python3 - "$credential_file" <<'PY'
import sys
from pathlib import Path
from src.platform.github.app_auth import GitHubAppCredentialError, app_jwt, parse_app_credential
try:
    app_jwt(parse_app_credential(Path(sys.argv[1]).read_text(encoding="utf-8")), 0)
except GitHubAppCredentialError as error:
    raise SystemExit(f"ERROR: {error}")
PY

ssm_path="/openci-tf/clone-token/${REPO//\//-}-control"
# shellcheck source=scripts/controller_key.sh
source "$(dirname "$0")/controller_key.sh"
key_id="$(controller_key_id "${OPENCI_TF_PROJECT:-openci-tf}" "$REGION")"
aws ssm put-parameter \
  --region "$REGION" \
  --name "$ssm_path" \
  --value "file://${credential_file}" \
  --type SecureString \
  ${key_id:+--key-id "$key_id"} \
  --overwrite >/dev/null
printf 'stored GitHub App credential at %s\n' "$ssm_path"
