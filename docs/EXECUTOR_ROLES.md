# Executor roles

openci-tf separates read-only plan work from mutation work with distinct IAM roles
and distinct Step Functions lanes.

## Roles and state ownership

| Role | Where it is created | Recipe |
|------|---------------------|--------|
| `openci-tf-executor-readonly` in the hub account | `hub-setup` in deploy state | `just deploy` |
| `openci-tf-executor-readonly` in a remote target account | target readonly state | `just target-create-aws-readonly <hub_account_id>` |
| `openci-tf-executor-poweruser` in the hub account | target poweruser state | `just target-create-aws-poweruser <hub_account_id>` |
| `openci-tf-executor-poweruser` in a remote target account | target poweruser state | `just target-create-aws-poweruser <hub_account_id>` |

`just target-create-aws-readonly` is for remote target accounts only and refuses
same-account hub mode. The hub readonly role is owned by `just deploy` so a single
Terraform state owns it.

`just target-create-aws-poweruser` is an explicit opt-in for accounts that may run
confirmed apply or destroy jobs. It works for both same-account and cross-account
targets.

## Lane binding

- Plan, destroy preview, drift and report require an explicit `role_name`,
  normally `<project>-executor-readonly`. The read lane rejects names ending
  in `-executor-local`, `-executor-remote` or `-executor-poweruser`. The legacy
  local and remote roles can carry PowerUserAccess even when the account
  alias has `enable_apply` disabled.
- Read and poweruser names must be distinct, ignoring case. A custom read
  role requires separately configured trust and read-only grants. The
  service checks the binding and cannot inspect the role's actual grants.
- The apply and destroy lanes assume `poweruser_role_name` only. If that field is
  missing or the role is absent, mutation jobs fail loud before Terraform can run.
- `enable_apply` on the account row gates mutation intent creation, but it does
  not grant credentials by itself. The poweruser role must also exist.
- Repository `require_approval` and folder-level `apply` / `destroy` gates remain
  independent checks before a confirmation token can start a mutation lane.

## State access contract

The supplied readonly roles have S3 object grants under `targets/` in their
configured state bucket. Each read session further restricts those grants.
It can read the selected state and read, create and delete its S3 native
lock file (`<key>.tflock`). The session explicitly denies object puts and
deletes everywhere else, including in a different bucket provisioned for
the role. Confirmed apply and destroy sessions also allow writing the
selected state. There is no DynamoDB lock table.

Use this conventional backend key for each registered folder.

```text
targets/<repo>/<folder>.tfstate
```

For a shared backend, [register the exact bucket and key](ACCOUNTS.md#shared-state-overrides-state_bucket--state_key)
and set both overrides in the folder.

The runner checks the entire inline session policy against a local limit of
1,800 characters before calling STS. Both bucket and key lengths count.
Read sessions group the exact bucket, state and lock ARNs in one allow
statement. A separate deny restricts writes to the lock, and listing still
requires the exact state or lock prefix. If the policy is too long, the
runner stops without shortening the key or widening permissions.

Executor roles cannot access the install control-plane state, source snapshots
or engine artifacts in the same bucket.

## Controller credentials

The supplied executor roles cannot read or decrypt anything under the hub account's
`/openci-tf/` SSM path. That covers the GitHub control credential, the webhook secret
and the stored module tokens. Private module tokens still reach a job through its
encrypted secrets file. Other SSM parameters and KMS keys stay available to your
Terraform code as the role's managed policy allows.

- **Updating:** `just deploy` updates the hub's readonly role. In a standalone install the
  poweruser role has its own state, so run `just target-create-aws-poweruser <hub-account-id>`
  as well. The add-on install updates both roles. Then follow
  [Move an existing install](GITHUB_TOKEN.md#move-an-existing-install).
- **Custom roles:** a role you create yourself does not get these rules. Do not give it
  `kms:Decrypt` on the foundation key, or access to `/openci-tf/` parameters.
- **Apply in the hub account:** the poweruser role can manage IAM, so it is an
  administrator-level role in its account. For a firm boundary between Terraform applies
  and the controller, use a [separate target account](ACCOUNTS.md) and do not create the
  poweruser role in the hub account.
