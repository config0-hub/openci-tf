# OIDC

This is a low priority idea. Nothing here is built or scheduled.

"OIDC support" could mean three different things. They differ in who signs the token
and what it unlocks.

## 1. GitHub Actions calls the openci-tf API

GitHub signs the token. A workflow exchanges it for a role in your AWS account, then
calls the [core API](../API.md) with SigV4. The API needs no change to accept it.

The role needs two separate grants. One without the other is refused.

- An IAM policy on the role must allow `execute-api:Invoke` on the API stage routes
  the workflow calls, such as `POST /runs` and `GET /runs/*`. Without it API Gateway
  refuses the request before openci-tf sees it.
- The [caller policy](../API.md#caller-policy) must list the role. That entry limits the
  role to `plan`, `drift` or `report` and to named repositories. Without it openci-tf
  refuses the request.

Give the workflow the API endpoint and its AWS Region as plain settings. The endpoint
is the `api_url` output of the install. The workflow signs requests for that endpoint
directly and never reads Terraform state. The `just api-*` recipes look the endpoint up
in the deployment's state, so they do not suit a workflow as they are. The workflow
role needs no access to the state bucket.

Apply and destroy stay in the pull request. A tested example workflow would be the
useful addition.

See [Configuring OpenID Connect in AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws).

## 2. openci-tf reaches target accounts

No OIDC is involved today. The hub Lambda role calls `sts:AssumeRole` on the
[executor roles](../EXECUTOR_ROLES.md) in each target account with a derived external
ID, and the job gets short-lived credentials. This works for AWS without a stored
cloud key, so OIDC would not replace a long-lived secret here.

## 3. openci-tf issues its own tokens

openci-tf would sign one token per run and publish an issuer URL with its public keys.
AWS, Google Cloud, Azure or Vault could then trust claims such as repository, folder and
action without trusting the hub account. Two other products offer this today. Read the
[Spacelift OIDC guide](https://docs.spacelift.io/integrations/cloud-providers/oidc) and the
[env zero OIDC guide](https://docs.envzero.com/guides/integrations/oidc-integrations).

It would add a public issuer endpoint, signing key storage and rotation, and claims that
become a security contract. Consider it if someone needs clouds other than AWS or cannot
accept a cross-account role.

The [GitHub App option](../GITHUB_TOKEN.md#use-your-own-github-app-instead) is unrelated.
It authenticates openci-tf to GitHub, not to a cloud.
