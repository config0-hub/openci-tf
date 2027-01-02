#!/usr/bin/env bash

# Log groups for removed hub Lambdas (standalone core API). Still listed so
# operator cleanup and `just verify-clean` detect legacy footprint.
legacy_product_log_group_names() {
  printf '/aws/lambda/%s-api\n' "$1"
}

product_log_group_names() {
  local p="$1"
  local hub_lambdas=(
    trigger-stepf parse-command validate-and-resolve render-pr
    intent-create intent-confirm finalize-run wake console
  )
  local engine_lambdas=(init-job worker finalizer)
  local run_folder_handlers=(
    prepare-and-submit poll-done collect persist-retry-attempt write-failure-manifest
  )
  local lane_suffixes=("" -apply -destroy)
  local lane handler suffix name

  for name in "${hub_lambdas[@]}"; do
    printf '/aws/lambda/%s-%s\n' "$p" "$name"
  done
  for name in "${engine_lambdas[@]}"; do
    printf '/aws/lambda/%s-%s\n' "$p" "$name"
  done
  printf '/aws/codebuild/%s-worker\n' "$p"
  for suffix in "${lane_suffixes[@]}"; do
    for handler in "${run_folder_handlers[@]}"; do
      printf '/aws/lambda/%s-run-folder%s-%s\n' "$p" "$suffix" "$handler"
    done
    printf '/aws/vendedlogs/states/%s-run-folder%s\n' "$p" "$suffix"
  done
  for lane in plan plan-destroy drift report apply-request destroy-request github-pr apply destroy; do
    printf '/aws/vendedlogs/states/%s-%s\n' "$p" "$lane"
  done
  legacy_product_log_group_names "$p"
}

# Print the names above that exist in the account, one per line. Fails when a
# list call fails. The prefixes also match other groups, so names must be equal.
existing_product_log_group_names() {
  local p="$1" prefix page name listed=$'\n'

  for prefix in "/aws/lambda/${p}-" "/aws/codebuild/${p}-worker" "/aws/vendedlogs/states/${p}"; do
    if ! page="$(aws logs describe-log-groups --log-group-name-prefix "$prefix" \
      --query 'logGroups[].logGroupName' --output text)"; then
      echo "ERROR: could not list log groups under ${prefix}" >&2
      return 1
    fi
    page=${page//$'\t'/$'\n'}
    listed+="${page}"$'\n'
  done
  while IFS= read -r name; do
    if [[ "$listed" == *$'\n'"$name"$'\n'* ]]; then
      printf '%s\n' "$name"
    fi
  done < <(product_log_group_names "$p")
}
