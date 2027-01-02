# Target accounts and cross-account planning

openci-tf uses a **hub** account for the service control plane and one or more
**target** accounts where repository Terraform/OpenTofu work runs. A folder's
`.openci_tf/config.yaml` selects a target with `account_alias`; the hub then
assumes the registered target role with `sts:AssumeRole` and an implementation-owned
ExternalId.

## Architecture

```text
GitHub webhook and PR comments
        │
        ▼
Hub account
  API Gateway (webhook) · Lambdas · Step Functions · settings table
        │
        │ sts:AssumeRole + derived ExternalId
        ├──────────────────────────────┐
        ▼                              ▼
Same-account target              Remote target account
readonly / poweruser roles       readonly / poweruser roles
state: openci-tf-state-<acct>    state: openci-tf-state-<acct>
```

Runtime planning does not use `AdministratorAccess`. Installation may require
administrator credentials, but executor roles and hub caller roles remain scoped
to the work they perform.

## Executor roles

Read-only PR work assumes the account row's `role_name`, normally
`openci-tf-executor-readonly`. Confirmed apply/destroy work assumes
`poweruser_role_name`, normally `openci-tf-executor-poweruser`, and only after the
account, repository, folder, token, and pinned-plan gates pass.

See [EXECUTOR_ROLES.md](EXECUTOR_ROLES.md) for role ownership and state-access
rules.

For an older alias, verify the split roles exist before re-registering it.
Use the project's `-executor-readonly` role for reads. Missing read names,
legacy `-executor-local` and `-executor-remote` roles, poweruser executors
and identical read and mutation names are rejected. Restart previews that
froze an unsafe role. If you supply custom names, verify their IAM permissions
and trust separately.

`just register-account` records both split role names by default. The
`account-set-apply` command only changes the gate. If an existing row
lacks `poweruser_role_name`, reads can still run, but mutations need
re-registration with an explicit poweruser role. Preserve the alias's
TTL and apply settings when replacing the row.

## Hub trust: enumerated accounts or the executor role pattern

In standalone installs the hub Lambda exec role may assume executor roles only
in the enumerated `target_account_ids`. In config0-addon installs
(`install_mode = "config0-addon"` on the deploy root) the hub role instead
trusts `arn:aws:iam::*:role/<project>-executor-*` by role-name pattern, so
extending into a new target account does not require a hub redeploy. In both
modes the target role's own trust policy (hub role principal plus the derived
ExternalId) remains the gate on who can actually assume it.

Target onboarding creates no per-target state bucket in either mode: the role
stack's backend needs an existing bucket (conventionally
`<project>-state-<target-account-id>`, or an existing shared bucket passed as
the second argument to `just target-onboard`).

## How read-only executors lock state

Read-only executors attach AWS managed `ReadOnlyAccess` for infrastructure APIs,
plus scoped permissions for Terraform backend state:

- The base role allows S3 object reads and writes under `targets/*`.
- The read session allows state reads and restricts object puts and deletes
  to the exact S3 lock file (`<key>.tflock`) beside the selected state.

Explicit deny rules block install/control-plane prefixes such as `bootstrap/`,
`deploy/`, `source/`, and `engine/`. Registered repositories should use backend
state keys under:

```text
targets/<repo>/<folder>.tfstate
```

## Onboard a target account

### Recommended journey

Use the [installation prerequisites](INSTALL.md#prerequisites) and export the
installation's `AWS_REGION` and `OPENCI_TF_PROJECT` in both sessions. For a
shared bucket, pass the same bucket name to subsequent target role recipes.

1. **Target account credentials**

   ```sh
   aws sts get-caller-identity   # must show the target account
   just target-onboard <hub-account-id>
   # optional custom bucket: just target-onboard <hub-account-id> <state-bucket-name>
   ```

   `target-onboard` checks the existing backend state bucket,
   stores the hub trust inputs in target-account SSM, and creates the readonly
   executor role.

2. **Hub account credentials**

   Check the hub identity with `aws sts get-caller-identity`.

   **Standalone** — `just register-target <alias> <target-account-id>` appends
   the target to `target_account_ids`, redeploys hub IAM, then registers the alias.

   **Config0 add-on** — for a new target use the tenant hub's project and region.
   Replace the alias and target ID below. Skip `just register-target` and
   `just deploy` because those recipes use the standalone backend.

   ```sh
   project="${OPENCI_TF_PROJECT:-openci-tf}"
   just register-account --alias prod --account-id 222222222222 \
     --region "${AWS_REGION:?set the hub region}" --table "${project}-settings" \
     --role-name "${project}-executor-readonly" \
     --poweruser-role-name "${project}-executor-poweruser"
   ```

   These new target aliases start with apply and destroy disabled. Registering a role
   name does not create that role. See [Apply and destroy](APPLY.md).

The ExternalId is derived in both accounts as `openci-tf-` plus the first 16
lowercase hex characters of SHA-256 over:

```text
openci-tf:<hub-account-id>:<target-account-id>
```

Runtime recomputes that value before assuming the target role and fails loud if
configuration does not match.

### Manual recovery path

Use lower-level recipes only when the bundled journey cannot run.

**Target account**

1. Confirm caller identity with `aws sts get-caller-identity`.
2. Ensure a backend state bucket exists (conventionally
   `openci-tf-state-<target-account-id>`, or any existing bucket passed
   explicitly). No lock table exists; state locking is the S3 native lock file
   (tofu/terraform >= 1.10 pass `use_lockfile=true` at init).
3. Store target-account install SSM values:
   - `hub_lambda_exec_role_arn`
   - `target_state_bucket_arn`
4. Run `just target-create-aws-readonly <hub-account-id>`.
5. Optionally run `just target-create-aws-poweruser <hub-account-id>` for
   accounts that may execute confirmed apply/destroy jobs.

**Hub account**

1. For standalone only, ensure `target_account_ids` includes the target account
   ID and run `just deploy` to refresh the hub assume-role allow list.
2. Register the account with `just register-account` as above. Re-registration
   replaces the row, so include any explicit role, TTL and apply settings.

## How `account_alias` selects the account

Each reportable folder has `.openci_tf/config.yaml` with `account_alias: <name>`.
For reads, `validate-and-resolve` freezes the DynamoDB account row
(`pk=account`, `sk=<alias>`) for `account_id`, `role_name`, optional
`poweruser_role_name`, derived `external_id`, and `max_ttl`.
`prepare-and-submit` checks the frozen role and recomputes the ExternalId
from the current hub and target accounts before assuming the role.

```text
arn:aws:iam::<account_id>:role/<role_name>
```

For mutation lanes it uses `<poweruser_role_name>` instead.

## How a run notices its result (`poll_seconds`)

When the engine writes a folder's result, S3 sends an event to a small Lambda.
An event that arrives in time normally ends the folder's wait early. Otherwise
the next look finds the result, if it comes before the run's deadline. The
optional key `poll_seconds` in `.openci_tf/config.yaml` sets the seconds between
two looks for every command of the folder. It is a whole number from 15 to 45,
and the default is 30. When a longer wait would reach the deadline, the run
waits 30 seconds instead.

A plan of 1,800 seconds also needs `execution_target: codebuild`, because the
default target, Lambda, stops after at most 900 seconds:

```yaml
account_alias: primary
execution_target: codebuild
timeout: 1800
poll_seconds: 45
```

`execution_target` applies to **read** lanes (`plan`, `plan_destroy`, `drift`,
`report`, and previews). It does not choose where confirmed **apply** or
**destroy** runs. Standalone mutations always use CodeBuild. Config0 add-on
mutations use the executor the integration supplies with the approved saved
plan. See
[Installation mode and mutation executors](APPLY.md#installation-mode-and-mutation-executors).

A lower value notices a finished run sooner and makes more calls, a higher value
suits a long run.

## Shared state overrides (`state_bucket` / `state_key`)

By default a folder's run session is scoped to the conventional pair
`<project>-state-<account-id>` / `targets/<repo>/<folder>.tfstate`. A folder
config may instead name the exact state object another system already writes:

```yaml
account_alias: primary
state_bucket: tenant-state-bucket
state_key: targets/<owner>/<repo>/<alias>/<account-id>/<region>/<project>/<stack>/<execgroup>/<stateful-id>/terraform.tfstate
```

Both keys must be set together and must mirror the folder's committed
`backend.s3` block. At run time `prepare-and-submit` resolves the effective
pair, checks it against the repository's `allowed_state_pairs` settings item
(`pk=allowed_state_pairs`, `sk=<repo>`, attribute `pairs` holding
`<bucket>/<key>` strings), and refuses the run when the pair is not
registered. If you omit both fields, the conventional pair still applies.
Make sure the role's bucket, folder settings and committed backend agree.
If they differ, locking can fail. Read sessions cannot put or delete objects
in another bucket even if the role has state write permissions there.

## How `tf report` spans accounts

`validate-and-resolve` discovers every folder with `.openci_tf/config.yaml` when
`tf report` runs. Folders may
reference different aliases; each run-folder execution assumes the matching target
role and uses that folder's backend state configuration. The outer state machine
fans out per folder and posts the summary comment last.

Adding another account does not change the PR command surface: onboard the target,
register an alias using the steps for your install mode, and point folders at
the new `account_alias`.

## Teardown and recovery

- Delete or disable account alias rows before removing target roles.
- For standalone only, remove the account ID from `target_account_ids` and redeploy hub IAM when the
  target should no longer be reachable.
- Destroy target roles from the target account with the matching
  `target-delete-aws-readonly` / `target-delete-aws-poweruser` recipes.
- Never destroy a bucket unless it is owned by the current install and intended
  for removal.
