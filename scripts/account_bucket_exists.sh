#!/usr/bin/env bash

# A legacy engine bucket may belong to a different account. In that case
# head-bucket returns 403 Forbidden, not 404.
# list-buckets scopes the probe to buckets owned by this account.
account_bucket_exists() {
  local name="$1" found err
  err="$(mktemp)"
  if ! found="$(aws s3api list-buckets --query "Buckets[?Name=='${name}'].Name" --output text 2>"$err")"; then
    cat "$err" >&2
    rm -f "$err"
    return 254
  fi
  rm -f "$err"
  if [ -n "$found" ] && [ "$found" != "None" ]; then
    return 0
  fi
  echo "NoSuchBucket: ${name} not in this account" >&2
  return 1
}

# Keep the old pair even if an interrupted deployment created only one bucket.
# A failed listing must never select a different name on upgrade.
engine_bucket_prefix() {
  local project="$1" account="$2" legacy prefix internal
  legacy="$(aws s3api list-buckets --query "Buckets[?Name=='${project}-internal' || Name=='${project}-done'].Name" --output text)" || return 1
  prefix="${project}-engine-${account}"
  if [ -n "$legacy" ] && [ "$legacy" != None ]; then
    prefix="$project"
  fi
  internal="${prefix}-internal"
  if (( ${#internal} > 63 )); then
    echo "ERROR: ${internal} exceeds the S3 limit of 63 characters" >&2
    return 1
  fi
  printf '%s\n' "$prefix"
}
