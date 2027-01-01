# Apply and destroy

openci-tf supports token-based two-step `tf apply` and `tf destroy` when the target account has `enable_apply` set, folders declare `apply.allow: true` or `destroy.allow: true`, and other gates pass.

## Per-folder mutation config

Per-folder `apply` and `destroy` blocks use independent `allow` gates (default false) and optional `grace_seconds` (apply default 15, destroy default 60, max 3600). Boolean shorthand (`apply: true`) is not supported; use a mapping with `allow: true`.

```yaml
apply:
  allow: true
  grace_seconds: 15   # optional; default 15; max 3600

destroy:
  allow: true
  grace_seconds: 60   # optional; default 60; max 3600
```

`apply.allow` and `destroy.allow` are enforced independently from the account-level `enable_apply` DynamoDB gate.

## Grace period and pinned plan show

After confirmation, the mutation outer Step Functions waits `grace_seconds` (Step Functions Wait) before starting each folder's inner/CodeBuild execution. Stopping the outer execution during that wait aborts before CodeBuild starts.

CodeBuild runs `tofu show` against the exact pinned plan artifact downloaded from the source plan run, then `tofu apply` with `-no-color` on that file. A failed show stops the mutation.

## Submission acknowledgement and progress comments

Engine acceptance is authoritative. The inner folder service writes create-only run-registry acceptance fields containing the trigger/execution identity before attempting the CodeBuild progress comment. Later notification updates are conditionally bound to that accepted identity and cannot change its `status`. The returned envelope keeps `submission_status: accepted`; a GitHub/API failure is recorded separately as `notification_status: failed`, `notification_failed: true`, and a compact redacted `notification_error`. Notification failure never turns accepted mutation work into a preparation failure.

Apply and destroy progress comments are transient. They include Step Functions and CodeBuild links while the mutation runs. The hidden `#openci-tf:::status_comment` marker for a run must remain the final non-empty line after any command context or Metadata so terminal render can delete the comment. Terminal apply/destroy success or failure requires that transient progress comment to be gone; a structurally invalid marker placement is not deleted silently.

## Commands

| Command | Step | Behavior |
|---------|------|----------|
| `tf plan --destroy <folders>` | single | Runs `terraform plan -destroy`, writes `tf/destroy.plan.tfplan` under the run prefix |
| `tf apply <folders>` | 1 | Creates an apply intent and posts a confirmation token |
| `tf apply confirm <token>` | 2 | Executes the pinned plan for each folder sequentially |
| `tf apply pipeline <name> [step <n>]` | 1 | Creates one apply intent for checkpoint `<n>` (one folder) |
| `tf destroy <folder>` | 1 | Creates a destroy intent using the folder's latest fresh destroy plan |
| `tf destroy confirm <token>` | 2 | Applies the pinned destroy plan sequentially |
| `tf destroy pipeline <name> [step <n>]` | 1 | Creates one destroy intent for checkpoint `<n>` in reverse order |

Multi-folder `tf destroy <csv>` is rejected. Use `tf destroy pipeline <name>` for ordered destroy.

A plain apply checks only the folders it names, one folder or a list. Their
fresh plans must come from one run. A folder can succeed even if the run fails.
Without policy rules, its plan can still qualify.

The pipeline preview keeps the listed folder order. The registry stores each
folder's step number, so a parallel group shares one number. A destroy preview
reverses the steps and keeps the listed order within each group.

Pipeline apply visits one folder per checkpoint. Destroy reverses the folder
order. Each checkpoint needs fresh plans from one run for its folder and all
later folders. From checkpoint 2 onward, its own plan must be newer than the
previous checkpoint's successful completion. Each checkpoint pins one plan
and uses a single-use confirmation token. See [Pipelines](PIPELINES.md).

## Ask-if tree (step 1)

Every failure posts a PR comment and ends the run in `IntentFailed`:

1. Each required folder's account registration has `enable_apply` set to true
   (default false) and an explicit `poweruser_role_name`. Enabling an older
   account alone may leave the role unset. Reads can still run without it.
2. Folder `.openci_tf/config.yaml` declares `apply.allow: true` or `destroy.allow: true` (default false)
3. If the repository requires approval, a reviewer must have approved the current PR head
4. Each required folder has a fresh, successful `plan` or `plan_destroy` for this PR
5. The PR head still matches the request and the plan run `commit_hash`
6. On success: persist a single-use token (600s TTL) and post `tf <action> confirm <token>`

Set `enable_apply` when registering an account (`just register-account ... --enable-apply true`) or later with `just account-set-apply <alias> true`. Provision `openci-tf-executor-poweruser` separately with `just target-create-aws-poweruser` in the **target** account; confirmed apply/destroy runs on the dedicated mutation outer state machines (`openci-tf-apply`, `openci-tf-destroy`) and inner machines (`openci-tf-run-folder-apply`, `openci-tf-run-folder-destroy`), assuming only the registered poweruser role.

## Review the intent before confirming

Check the full pinned commit, source execution, folder, AWS account ID and
state target in the intent comment. The state target is the S3 location
selected by folder config or the deployment default. Check the repository's
backend against it. A pipeline prompt covers just the current checkpoint.

**An ordinary apply can delete or replace resources even when `destroy.allow`
is false.** The prompt shows counts from the pinned execution's checksum-verified
plan output. The destroy count includes the delete part of replacements.
Missing, unreadable or unrecognized output gives an unknown-count warning.
Review the source plan for the exact resources. The warning does not change
which operations the saved plan performs.

GitHub review is optional by default. With `require_approval` enabled, at
least one reviewer's latest decision must approve this commit. A later comment
leaves the decision in place. Dismissal or a request for changes withdraws
that reviewer's approval. A review can predate the preview. An authorized
writer can both request and confirm, including through automation.
Confirmation alone does not establish human review.

## Another pull request applied to the same state

Suppose pull request 12 applied and has not merged. A plan of pull request 13 is
made from a branch without those changes, so it can remove or revert what 12
applied. OpenCI TF warns about it in three places:

- the plan, report, drift, or destroy preview comment, and the pipeline preview;
- the apply or destroy prompt, checked again when the prompt is created;
- the folder on the console run page, as checked when that run finished.

The warning links the earlier pull request with its title, author, and apply
date. The author opened the pull request and is not necessarily the person who
applied. The warning blocks nothing and changes no plan, lock, or approval.
Its destroy count covers only the folders it lists, so it can be lower than the
total of a pipeline preview. Recognized secrets in the title are redacted.

For an ordinary plan or apply, review the earlier pull request, merge the changes
that should stay, update the branch, and plan again. For a destroy, merging or
updating the branch does not protect those resources. A confirmed destroy can
remove them even after the earlier pull request is merged. Review the planned
deletions and do not confirm the destroy if the resources should stay.

Each successful folder apply or destroy replaces one registry row for its state.
A state is the trigger, repository, and resolved S3 state location, so two
folders that share a `state_key` warn about each other. There is no warning when
the latest successful mutation was a destroy or came from the same pull request,
or when the earlier pull request is merged. If GitHub cannot be read, the warning
says the merge status could not be checked.

Limits:

- Applies from before this version, or older than the registry retention (90 days
  by default), are not known. Neither are applies made outside OpenCI TF, or
  through another repository or trigger that uses the same state.
- Only the latest successful mutation of a state counts. An apply that failed
  partway can have changed resources and gives no warning.
- The branch contents are not compared. A branch that already contains the
  earlier changes still gets the warning until that pull request merges. After
  the merge the warning stops, even for a branch that was not updated and for a
  destroy that can still remove those resources.
- Merged means that GitHub reports the pull request as merged, into any base
  branch. Its changes may not be on the default branch.
- Runs started through the API without a pull request get no warning.
- A registry read or write failure is logged and can hide a warning. It never
  fails the run.

## State machines and roles

| Lane | Outer Step Function | Inner Step Function | Assumed target role |
|------|--------------------|--------------------|---------------------|
| Read (`plan`, `drift`, `report`, `plan_destroy`) | `openci-tf` | `openci-tf-run-folder` | `openci-tf-executor-readonly` (registered `role_name`) |
| Apply confirm | `openci-tf-apply` | `openci-tf-run-folder-apply` | `openci-tf-executor-poweruser` (`poweruser_role_name`) |
| Destroy confirm | `openci-tf-destroy` | `openci-tf-run-folder-destroy` | `openci-tf-executor-poweruser` (`poweruser_role_name`) |

The read outer machine creates the intent. Before consuming the token, confirmation
checks the open PR and pinned head, current review requirement, folder permissions,
account authorization and frozen account binding. It rechecks the successful folder
record, manifest, expiry, plan metadata, binary digest and any policy checks against
the original source run. For pipelines this includes the remaining folders and
the prior checkpoint requirement. Only the current checkpoint executes.

Both issuance and confirmation check the bounded registry history for later
mutations on this PR and head. If an apply succeeds for A and fails for B,
older apply and destroy plans for A are stale even though the run failed.
Only a successful mutation of the folder itself invalidates its plans this way.
A failed or skipped folder does not invalidate its own plans.

Without policy rules, a newer unchecked preview alone does not invalidate an
existing token or replace its pin. With rules, the current checks must still
admit the plan and a newer plan decision can invalidate it. Request a fresh plan and intent after
a refusal. These checks run at confirmation. During the subsequent grace period,
stop the outer execution to cancel before the folder starts.

## Terminal mutation comment structure

Successful apply and destroy terminal comments follow the same layout as plan
comments: a prominent `## openci-tf command` block with **Requested command** and
**Commit**, then one collapsible per folder (or one aggregate collapsible for
multi-folder pipeline apply). Structural labels use sentence case (`Plan`,
`Execution`, `Artifacts`, `Metadata`). Mutation Plan headings are neutral (no
drift/security icons). Outcomes use explicit text such as `Apply succeeded ✅`
or `Destroy succeeded ✅` in the folder summary line.

Execution links use lowercase `step function` and `codebuild`. Report and plan
comments may show Step Functions only; apply/destroy show both when present.
Artifact categories are nested collapsibles (`Run artifacts`, `Plan artifacts`,
`Apply artifacts` / `Destroy artifacts`). Operational IDs (run ID, source plan
run ID, triggering and confirmation comment IDs) live only in the collapsed
Metadata section; confirmation tokens remain redacted.

Multi-folder pipeline apply and destroy update one stable managed PR comment after
each checkpoint. The comment shows the pinned plan and confirmation status.
When another checkpoint remains, it asks for a full `tf plan pipeline <name>`
or `tf plan --destroy pipeline <name>` before the next numbered step.
The long IMPORTANT/CAUTION fresh-plan explanation appears only while the current
checkpoint is waiting for confirmation; terminal checkpoint success or failure omits it.
Aggregate destroy summaries for ad hoc single-folder destroy still list every folder
with `Destroy succeeded ✅` (or failed/skipped variants).

## PR comment lifecycle

1. `tf apply <folders>` is recorded as `accepted` in the durable audit comment
   (see [docs/GITHUB_WEBHOOK.md](GITHUB_WEBHOOK.md)). The request comment is
   not deleted yet.
2. Intent creation posts the intent comment with `tf <action> confirm <token>`.
   The comment also carries a fenced JSON block with `intent_id`,
   `confirm_token`, `expires_at`, `pipeline`, and `step` so automation can read
   the token as a field (see the machine-readable intent block in
   [docs/PIPELINES.md](PIPELINES.md)). Its command context links to the
   still-live request comment and says cleanup is deferred to the terminal
   comment.
3. `tf apply confirm <token>` is recorded as `accepted` with the token redacted.
   `confirm_handler` consumes the token but deletes nothing on success.
4. The terminal apply/destroy comment is posted with a command context block.
   Only then does the render handler delete the request, intent, and
   confirmation comments by id and sweep bot-authored comments that still
   contain the spent token.
5. If confirmation fails for the current intent, the failure comment is posted
   first and the same three comments are deleted afterwards. A token copied from
   another PR or submitted for the wrong action deletes only the failed
   confirmation comment.

Early mutation failures (before or during confirmation) render a failure comment
through `RenderPipelineFailure`; the mutation start input initializes
`requested_comment_id`, `requested_comment_body`, `intent_comment_id`, and
`consumed_confirm_token` to null so that route always has its inputs.

## Token semantics

- 6–8 hex characters, crypto-random
- Stored in the run registry table under `intent#<token>`
- Single-use via conditional DynamoDB update
- Confirm requires write access and matching PR head SHA

## S3 layout

Apply consumes only `openci-tf/<repo>/<source_run_id>/<folder>/tf/plan.tfplan`.

Destroy consumes only `openci-tf/<repo>/<source_run_id>/<folder>/tf/destroy.plan.tfplan`.

Apply/destroy runs write `apply.out` / `destroy.out` and `manifest.json` under their own execution ID prefix. Manifests record `source_plan_run_id`.

## Execution ID

User-facing comments and API aliases use **Execution ID** for the outer run identifier in S3 paths and PR comments.
