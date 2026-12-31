# OIDC

Status: idea, low priority. Nothing here is built or scheduled.

"OIDC support" could mean three different things. They differ in who signs the token
and what it unlocks.

## 1. GitHub Actions calls the openci-tf API

GitHub signs the token. A workflow exchanges it for a role in your AWS account, then
calls the [core API](../API.md) with SigV4. This needs no openci-tf change, because the
API already accepts any IAM role that the caller policy lists. The policy also limits
that role to `plan`, `drift` or `report` and to named repositories. Apply and destroy
stay in the pull request. A tested example workflow would be the useful addition.

See [Configuring OpenID Connect in AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws).

## 2. openci-tf reaches target accounts

No OIDC is involved today. The hub Lambda role calls `sts:AssumeRole` on the
[executor roles](../EXECUTOR_ROLES.md) in each target account with a derived external
ID, and the job gets short-lived credentials. This works for AWS without a stored
cloud key, so OIDC would not replace a long-lived secret here.

## 3. openci-tf issues its own tokens

openci-tf would sign one token per run and publish an issuer URL with its public keys.
AWS, Google Cloud, Azure or Vault could then trust claims such as repository, folder and
action without trusting the hub account. Spacelift and env zero offer this:

- [Spacelift: OpenID Connect](https://docs.spacelift.io/integrations/cloud-providers/oidc)
- [env zero: OIDC integrations](https://docs.envzero.com/guides/integrations/oidc-integrations)

It would add a public issuer endpoint, signing key storage and rotation, and claims that
become a security contract. Consider it if someone needs clouds other than AWS or cannot
accept a cross-account role.

The [GitHub App option](../GITHUB_TOKEN.md#use-your-own-github-app-instead) is unrelated.
It authenticates openci-tf to GitHub, not to a cloud.
