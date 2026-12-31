#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MOCK_DIR="$(mktemp -d)"
trap 'rm -rf "$MOCK_DIR"' EXIT
export MOCK_DIR PYTHONPATH="$ROOT" PATH="$MOCK_DIR:$PATH" AWS_REGION=eu-west-1
cat >"$MOCK_DIR/aws" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-} ${2:-}" == "kms describe-key" ]]; then
  [[ "${MOCK_FOUNDATION:-present}" == present ]] && exit 0
  echo "An error occurred (NotFoundException) when calling the DescribeKey operation" >&2; exit 254
elif [[ "${1:-} ${2:-}" == "iam get-role-policy" ]]; then
  echo '{"PolicyDocument": {"Statement": [{"Sid": "DecryptControllerParameters"}]}}'; exit 0
fi
printf '%s\n' "$@" >"$MOCK_DIR/args"
while [[ $# -gt 0 ]]; do
  if [[ "$1" == --value ]]; then
    path="${2#file://}"
    cp "$path" "$MOCK_DIR/stored"
    stat -c %a "$path" >"$MOCK_DIR/mode"
    printf '%s' "$path" >"$MOCK_DIR/path"
  fi
  shift
done
MOCK
chmod +x "$MOCK_DIR/aws"
openssl genrsa -out "$MOCK_DIR/app.pem" 2048 2>/dev/null
install_app() {
  "$ROOT/scripts/install_github_app.sh" --repo org/repo --installation-id 456 "$@" >"$MOCK_DIR/out" 2>&1
}

install_app --app-id 123 --private-key-file "$MOCK_DIR/app.pem"
for want in put-parameter eu-west-1 /openci-tf/clone-token/org-repo-control SecureString alias/openci-tf-foundation; do
  grep -Fxq -- "$want" "$MOCK_DIR/args"
done
jq -e --rawfile key "$MOCK_DIR/app.pem" \
  '. == {app_id: "123", installation_id: "456", repository: "org/repo", private_key: $key}' "$MOCK_DIR/stored" >/dev/null
[[ "$(<"$MOCK_DIR/mode")" == 600 ]]
[[ ! -e "$(<"$MOCK_DIR/path")" ]]
if grep -qF -- "$(sed -n 2p "$MOCK_DIR/app.pem")" "$MOCK_DIR/args" "$MOCK_DIR/out"; then
  echo "FAIL: the private key was printed or passed as an argument" >&2; exit 1
fi
(( $(wc -c <"$MOCK_DIR/stored") <= 4096 ))
echo "PASS: the App credential is stored as one private SecureString"

refuse() {
  local label="$1"; shift
  rm -f "$MOCK_DIR/args"
  if install_app "$@"; then echo "FAIL: $label" >&2; exit 1; fi
  [[ ! -e "$MOCK_DIR/args" ]]
  echo "PASS: refuses $label before AWS"
}
echo "not a key" >"$MOCK_DIR/bad.pem"
refuse "a file that is not a key" --app-id 123 --private-key-file "$MOCK_DIR/bad.pem"
refuse "an app ID that is not a number" --app-id my-app --private-key-file "$MOCK_DIR/app.pem"
refuse "a missing key file" --app-id 123 --private-key-file "$MOCK_DIR/none.pem"
