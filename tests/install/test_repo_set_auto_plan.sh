#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MOCK_DIR="$(mktemp -d)"
trap 'rm -rf "$MOCK_DIR"' EXIT
export MOCK_ARGS="$MOCK_DIR/args"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" >"$MOCK_ARGS"\nexit "${MOCK_RC:-0}"\n' >"$MOCK_DIR/aws"
chmod +x "$MOCK_DIR/aws"
export PATH="$MOCK_DIR:$PATH" AWS_REGION=eu-west-1 OPENCI_TF_PROJECT=acme

for pair in on:true off:false; do
  "$ROOT/scripts/repo_set_auto_plan.sh" --trigger-id my-repo --auto-plan "${pair%:*}" >/dev/null
  for want in update-item eu-west-1 acme-settings '{"pk":{"S":"repo"},"sk":{"S":"my-repo"}}' \
    'SET auto_plan = :val' 'attribute_exists(pk)' "{\":val\":{\"BOOL\":${pair#*:}}}"; do
    grep -Fxq -- "$want" "$MOCK_ARGS" || { echo "FAIL: missing $want" >&2; exit 1; }
  done
done
echo "PASS: the switch updates one existing repository row"

rm "$MOCK_ARGS"
if "$ROOT/scripts/repo_set_auto_plan.sh" --trigger-id my-repo --auto-plan true 2>/dev/null; then
  echo "FAIL: accepted an unknown value" >&2; exit 1
fi
[[ ! -e "$MOCK_ARGS" ]]
echo "PASS: an unknown value is refused before AWS"

if MOCK_RC=254 "$ROOT/scripts/repo_set_auto_plan.sh" --trigger-id typo --auto-plan on >"$MOCK_DIR/out"; then
  echo "FAIL: reported success for a missing row" >&2; exit 1
fi
[[ ! -s "$MOCK_DIR/out" ]]
echo "PASS: a missing repository row fails"
