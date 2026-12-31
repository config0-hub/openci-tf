#!/usr/bin/env bash
# Choose the KMS key for a credential that only the controller may read. Sourced.

# IAM answers NoSuchEntity both for a missing role and for a role without the policy.
role_is_missing() { # <get-role-policy error>
  grep -q 'NoSuchEntity.*The role with name' <<<"$1"
}

# Print the foundation key alias, or nothing when the foundation does not exist yet.
# Before the key is used, the deployed webhook role must be able to decrypt with it.
controller_key_id() { # <project> <region>
  local project="$1" region="$2" alias="alias/$1-foundation" role="$1-lambda-role" out
  if ! out="$(aws kms describe-key --region "$region" --key-id "$alias" 2>&1 >/dev/null)"; then
    if grep -q 'NotFoundException' <<<"$out"; then
      echo "NOTE: ${alias} does not exist yet, so this value uses the default SSM key." >&2
      echo "      After the install, run: just protect-controller-secrets" >&2
      return 0
    fi
    printf 'ERROR: could not look up %s:\n%s\n' "$alias" "$out" >&2
    return 1
  fi
  if out="$(aws iam get-role-policy --role-name "$role" --policy-name "${project}-lambda-policy" --output json 2>&1)"; then
    grep -q 'DecryptControllerParameters' <<<"$out" || {
      echo "ERROR: role ${role} cannot decrypt with ${alias} yet. Deploy this release first, then retry." >&2
      return 1
    }
  elif ! role_is_missing "$out"; then
    printf 'ERROR: could not read the policy of %s:\n%s\n' "$role" "$out" >&2
    return 1
  fi
  printf '%s\n' "$alias"
}
