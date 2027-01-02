# Apply and destroy

openci-tf supports token-based two-step `tf apply` and `tf destroy` when the target account has `enable_apply` set, folders declare `apply.allow: true` or `destroy.allow: true`, and other gates pass.

## Per-folder apply and destroy config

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

## Installation mode and mutation executors

**Standalone** installs always run confirmed **apply** and **destroy** on
CodeBuild in the hub account. Operators can open the linked build to stop an
active mutation. OpenCI-TF never routes standalone mutations to Lambda.

**Config0 add-on** installs are integrated: for each confirmed apply or destroy,
the integration supplies which executor runs (Lambda through the execution
engine, or CodeBuild). That choice is tied to the approved saved plan. OpenCI-TF
honors the supplied choice for dispatch and pull request comments. It does not
pick the executor from pull request text, folder `execution_target`, remaining
folder deadlines, or OpenCI-TF budget overhead. If the integration does not
supply a valid executor for the confirmed mutation, preparation fails before
submit and **no** mutation starts.

Folder `execution_target` still selects Lambda vs CodeBuild for **read** work
only (`plan`, `plan_destroy`, `drift`, `report`, and previews). It does not
override integrated mutation routing or standalone CodeBuild routing.

There is no silent fallback from one executor to the other after dispatch, and
no blind replay on uncertain delivery. When Lambda is the chosen executor,
preparation checks that the folder execution budget fits the deployed engine
worker limit exposed to integrated mutation prepare Lambdas at deploy. When the
budget does not fit, preparation fails and **no** mutation starts. See
[Install modes](INSTALL.md#install-modes-and-mutation-routing).

## Grace period and pinned plan show

After confirmation, the mutation outer Step Functions waits `grace_seconds`
(Step Functions Wait) before starting each folder's inner execution. Stopping the
outer execution during that wait aborts before the folder is sent to its executor.

On **standalone**, confirmed apply and destroy always submit CodeBuild. CodeBuild
runs `tofu show` against the exact pinned plan artifact from the source plan
run, then `tofu apply` or destroy with `-no-color` on that file. A failed show
stops the mutation.

On **config0 add-on**, the inner lane submits the pinned mutation to the
executor the integration chose for that approved plan: either the same CodeBuild
path as standalone, or the execution engine init path used for Lambda plans.
Progress and terminal comments name **CodeBuild** or **Lambda** to match what
was recorded at submission.

## Submission acknowledgement and the comment of a run

Engine acceptance is authoritative. The inner folder service writes create-only
run-registry acceptance fields containing the trigger/execution identity before
attempting the progress comment. Later notification updates are conditionally
bound to that accepted identity and cannot change its `status`. The returned
envelope keeps `submission_status: accepted`; a GitHub failure is recorded
separately as `notification_status: failed`, `notification_failed: true`, and a
compact redacted `notification_error`. Notification failure never turns accepted
apply or destroy work into a preparation failure. **Accepted** means the
executor received the job, not that Terraform finished. Terminal success or
failure appears only after collection and render replace the progress comment.
Stopping the outer execution or cancelling a webhook delivery is not proof that
a running apply stopped or that nothing changed.

Read-only plan and drift comments on the same pull request use the five-column summary table
and collapsed setup, plan, security, and cost sections described in
[Result comments](GITHUB_WEBHOOK.md#result-comments). Apply and destroy keep their own
confirmation and terminal layout.

Each apply or destroy run has one pull request comment. The confirmation prompt becomes the
progress of the run and then its result:

| Step | What the comment shows |
| --- | --- |
| Requested | What will change, and the command that confirms it |
| Confirmed | Each folder and its wait before it starts |
| Running | The folder sent to its executor (CodeBuild or Lambda per installation), the folders before it with their results, and the next folder with its wait |
| Ended | The result, or why the run stopped |

- The last line of the comment is hidden and names the run:
  `<!-- openci-tf:mutation-run run:<run-id> state:progress -->` or `state:result`. openci-tf finds
  the comment by it. Progress never replaces a result, also when a step is repeated.
- If someone deletes the comment, or GitHub refuses an edit of it, openci-tf posts a new one. The rest of
  the run, its result and a later warning go to that new comment. The old one keeps its last text if it is
  still there, so it can still show progress after the run ended.
- Nothing updates the comment while the next folder waits. The folder before it can have ended by
  then. So the comment names the executor it was sent to and not that the folder still runs. Its
  result appears when the next folder starts or the run ends.
- While a later folder still has to wait, the comment says how to stop the run in that wait. Stop the
  outer Step Functions execution. That does not undo Terraform changes already made, and it does not
  stop a folder that was already sent to CodeBuild or to a Lambda apply.
- On standalone, once CodeBuild is running, open the linked build to stop the mutation. On
  integrated runs, CodeBuild mutations can be stopped the same way. An active Lambda mutation
  cannot be stopped from GitHub or by stopping the outer execution; wait for the result or
  inspect the engine execution. Cancellation during a grace wait only prevents later folders
  from starting.
- Every run has its own comment, so the results of earlier runs stay. Each step of a pipeline is
  its own run.
- If someone stops the Step Functions execution, or it reaches its time limit, openci-tf cannot
  update the comment. The comment then keeps its last progress. Check the execution for the end of
  the run.

### Read the outcome from automation

Older releases posted a new comment for each step of a run. Now one comment changes in place, and its
title changes with it. `## tf apply intent created` is now `## Confirm this apply: ...`, and for a
destroy `## Confirm this destroy: ...`. A script that searches for the old title, or that only reads
new comments, misses the progress and the result. Titles and sentences can change again. Use these
instead:

- **Confirm:** read the [JSON block](PIPELINES.md#machine-readable-intent-block). Its fields are
  unchanged, and prompts of older releases have the same block. It is there only until the run starts
  or is refused.
- **Progress and end:** read the prompt comment again by its id, or handle the `edited` event of
  `issue_comment`. The hidden last line says `state:progress` or `state:result`. `state:result` means
  that the run ended or stopped. It does not mean that the run succeeded. Accept the line only from
  the account that posts the comments of openci-tf. The comment can be gone, or stay at
  `state:progress` because GitHub refused an edit. So look at all comments with the same `run:<run-id>`.
  Use the one with `state:result`, or the newest one if none has it.
- **Success or failure:** read the terminal comment again when the hidden last line shows
  `state:result`. The title names the outcome (`Apply succeeded`, `Apply failed`, `Destroy succeeded`,
  or `Destroy failed`, and similar). The folder table under **Apply** or **Destroy** shows per-folder
  status using the labels in the [results table](#terminal-mutation-comment-structure) below (`succeeded ✅`,
  `failed ❌`, `result unknown ❔`, `not run ⏭️`). Use the `run:<run-id>` from the hidden line of the
  prompt or result comment, not the audit row for `tf apply confirm` alone. That audit row belongs to
  the confirmation command; it does not prove that anything was applied or destroyed.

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

The intent comment opens with a three-column summary table: folder, AWS account
ID, and change counts (deletions and replacements apart when the plan text proves
both). Then it shows the confirmation command and its UTC deadline to the second.

Check the full pinned commit, source execution, folder, AWS account ID and
state target under **Pinned plans and state**, and under **Resource changes and pins**
when that block is present. The state target is the S3 location selected by folder
config or the deployment default. Check the repository's backend against it. A
pipeline prompt covers just the current checkpoint.

A state target longer than 200 characters shows its first 200 characters and a
short hash, such as `[truncated sha256:0a1b2c3d4e5f]`. Compare the visible part with
the bucket and key of the folder's backend at the pinned commit. Then read the rest
in the source: `state_bucket` and `state_key` in the folder's `.openci_tf/config.yaml`,
or the [default location](ACCOUNTS.md#shared-state-overrides-state_bucket-state_key)
if they are not set. The bucket and the full key must match the backend. Do not confirm
from the visible part alone, because two long keys can start the same. The hash tells
long targets apart. It is taken after the prompt cleans the text for Markdown, for example
repeated spaces, backticks and `|`, so a hash of the path as you wrote it can differ.

The prompt gives the time when the confirmation ends, to the second and in UTC. It is the same moment as
`expires_at` in the JSON block.

Up to 10 deleted and 10 replaced resources of each folder appear under
**Resource changes and pins** when the plan text names every one of them. A longer
list says how many more there are. If the plan text is incomplete, the table still
shows totals and a warning, and names none.

A prompt for many folders can pass the GitHub comment limit. It is then shortened in
steps, and a notice above the table says what is missing:

1. The names of the resources are left out of the collapsed sections.
2. Per-folder apply times for earlier pull requests are left out of **Earlier pull request on shared state**.
3. Folder warnings in the collapsed sections shorten to "check its plan", with one notice.

Every row of the summary table, the confirm command and the JSON block always stay.
Links to earlier pull requests stay in **Earlier pull request on shared state** on the
intent prompt as one factual linked line per pull request.

**An ordinary apply can delete or replace resources even when `destroy.allow`
is false.** The prompt shows counts from the pinned execution's checksum-verified
plan output. Deletions and replacements are counted apart when the plan text lists every change.
Otherwise the prompt gives the printed total, "replacements included". A plan with imports also
shows the number to import.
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
- the apply or destroy intent prompt, checked again when the prompt is created (under
  **Earlier pull request on shared state**);
- the folder row in run history when that run finished.

Plan, preview and per-folder comments keep earlier pull request facts inside a
collapsed **Earlier pull request on this state** section: one linked line per
pull request with merge status, without the retired merge-or-update advice. The
intent prompt uses the same linked facts under **Earlier pull request on shared
state**, and adds per-folder apply times and destroy counts there. Run history
still stores the title and author when GitHub returned them.
The author opened the pull request and is not necessarily the person who applied.
The warning blocks nothing and changes no plan, lock, or approval.
Its destroy count covers only the folders it lists, so it can be lower than the
total of a pipeline preview. Recognized secrets in a title are redacted.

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
- A registry read or write failure is logged and can hide a warning. It never
  fails the run.

## State machines and roles

Default project name `openci-tf`. See [Design](DESIGN.md) for the full routing map.

| Phase | Outer Step Function | Inner Step Function | Assumed target role |
|------|---------------------|---------------------|---------------------|
| `tf plan …`, automatic plan | `openci-tf-plan` | `openci-tf-run-folder` | `openci-tf-executor-readonly` (`role_name`) |
| `tf plan --destroy …` | `openci-tf-plan-destroy` | `openci-tf-run-folder` | readonly |
| `tf drift pipeline …` | `openci-tf-drift` | `openci-tf-run-folder` | readonly |
| `tf report` | `openci-tf-report` | `openci-tf-run-folder` | readonly |
| `tf apply …` (intent) | `openci-tf-apply-request` | (intent gate only) | n/a |
| `tf destroy …` (intent) | `openci-tf-destroy-request` | (intent gate only) | n/a |
| `tf apply confirm <token>` | `openci-tf-apply` | `openci-tf-run-folder-apply` | `openci-tf-executor-poweruser` (`poweruser_role_name`) |
| `tf destroy confirm <token>` | `openci-tf-destroy` | `openci-tf-run-folder-destroy` | poweruser |

Apply-request and destroy-request outers create the intent. Before consuming the token, confirmation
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

The comment of an apply or destroy ends as its result. This is a confirmed apply of one folder
that failed:

```markdown
## Apply failed ❌: `infra/vpc`

openci-tf stopped while the folders ran.

### ❌ `infra/vpc`

**Completed before it stopped:** 1 created, 0 updated, 0 deleted.

**Not confirmed**

- `aws_vpc.main`: create failed, and may be partly done

**Error during apply:** `creating EC2 VPC: limit exceeded`
**Where:** `main.tf` line 19
**Resource:** `aws_vpc.main`

openci-tf did not roll anything back, and the state may have changed.

openci-tf run failed at RunFoldersSequential. See [Step Functions execution](...).

**Requested command:** `tf apply infra/vpc` · **Commit:** `aaaaaaa`
Requested by sample-requester. Confirmed by sample-confirmer.
```

**Run details and files** of that comment has one list for each folder it shows:

```markdown
**Folder `infra/vpc`**

- Target account: `123456789012`
- Source plan run ID: `1786000000000.abc12345`
- [CodeBuild job](...) in hub account `210987654321`. Switch the AWS console to this account first.
- Run files: [manifest.json](...)
- Plan files: [plan-show.out](...)
- Apply files: [apply.out](...)
```

**Config0 add-on** mutations use the same list shape. When the folder ran on CodeBuild,
the CodeBuild line appears. When it ran on Lambda, the list can include:

```markdown
- This destroy ran on Lambda.
```

Terminal comments use past tense for the executor. In-progress comments say when an
active apply or destroy cannot be stopped, or when to open the CodeBuild job to stop it.

Standalone apply and destroy always show CodeBuild when a build id was recorded.
Config0 integrated apply and destroy follow the executor choice recorded for that run.

`plan-show.out` is the full text of the approved plan, and `apply.out` or `destroy.out` is the
log. Each line appears only when its source is recorded:

- A file is linked only when the run recorded the manifest, the manifest lists the file, and the
  file still matches its checksum. A file over 256 KiB or one that expired is not linked. Without
  a manifest that can be trusted there is no file link and no source plan run ID.
- If the run has no copy of the approved plan, the list links the verified plan text of the
  source run.
- A run that ended before openci-tf collected its files has a manifest without files. Then the
  list has no log link. For CodeBuild apply or destroy, read the log in the CodeBuild job when
  a link exists.
- The CodeBuild link appears only when the folder ran on CodeBuild. It comes from the recorded
  submission of that attempt, or from a search of recent builds for it.
- If the links are too long for one comment, the list says how many folders it leaves out.

The **Step Functions execution** link is always the way back to the run. In that execution, open
`RunFoldersSequential` and then the inner execution of the folder. The output of its
`PrepareAndSubmit` step records `codebuild_build_id` on CodeBuild lanes and
`engine_execution_arn` on engine Lambda lanes. If the comment has no build link, use Step
Functions and, when the folder ran on Lambda, the recorded engine execution identity before you
treat the folder as finished.

| Result | Meaning |
| --- | --- |
| `succeeded ✅` | The command finished. The totals are the ones it printed. Without them the comment says that they were not recorded. |
| `failed ❌` | The command stopped. The comment lists what finished, and what failed or never reported a result. |
| `result unknown ❔` | No result was recorded, or openci-tf stopped waiting at the deadline. The command may still be running and resources may have changed. Check that it has ended before you plan again. |
| `not run ⏭️` | The folder was skipped. |

A failed or unconfirmed resource can be partly changed, so the comment never says
that it was not applied. Recovery always starts from a new plan, because the old plan no longer
matches the state.

If the tool printed several errors, the comment counts them and shows each one with its file,
line, and resource, as far as the tool printed them. It shows up to 16 errors of a folder. If a run
stopped early and several folders failed, it shows 3 of each. It says how many are left out. Errors are redacted
before they are cut. Lines of your code are never shown, because they can hold a value.

Logins appear without `@`. They are left out when they were not recorded, and the
pull request author is never used in their place.

If a run stops before its normal result, its comment says so instead. It shows each selected folder from its recorded row. A folder without a row
reads "No result was recorded". If that folder was sent to an executor, the comment can say that
it may still be running and links CodeBuild when applicable. A long list shows failed and
unconfirmed folders first. The comment says that nothing changed only when the
run stopped before it started a folder.

Each stopped apply or destroy keeps its own comment. A later failure, of a read-only run or of
another apply or destroy, does not replace it. A failed read-only run replaces the failure
comment of the previous failed read-only run.

### When another run holds the folder

A confirmed apply or destroy does not wait for a folder that is in use. It stops before its first
folder and changes nothing:

```markdown
## Apply not started ⏭️: `infra/vpc`

`infra/vpc` is in use by another run (destroy) from PR #12. openci-tf did not start any folder, ...
```

The confirmation is used up, so the next apply needs a new plan and a new confirmation. The
comment names the other run and its pull request only when they are recorded. A pipeline step
works the same way, and the stored results of other steps do not change. A step that stops before
it starts for another reason reads `Apply not started ❌` or `Apply failed ❌` and gives that reason.

After a success outside a pipeline, the title also names the account. **Show the approved
plan** holds the pinned plan. It is what was approved, not proof of what was applied. **Run
details and files** holds the Step Functions link, the CodeBuild link when the folder used
CodeBuild, the files, the run IDs, and links to the request and confirmation comments.
Confirmation tokens stay redacted in every comment.
The files include `plan-show.out`, the full text of the approved plan. If the run has no
copy of its own, the details link the plan text of the source run. The manifest, the plan text
and the log are linked only when they can be verified, as in the list above.

The plan text appears only when it matches the checksum in the manifest of its run. Text
that is missing, changed, or expired is named as not shown or not available. The comment of
a failed plan, drift check, or report still links the files that its manifest does not list,
so its logs stay within reach.

The result of a pipeline step lists each recorded checkpoint with its result and printed totals,
also the earlier ones, and keeps each approved plan one click away. A long plan is cut, and the comment says what is
not shown. Each update hides the secrets that openci-tf recognizes now in the plans of earlier
steps too. A run that stopped early is not counted in that list. So an earlier
confirmed success stays listed after a repeat of that step stops. The long IMPORTANT/CAUTION fresh-plan explanation appears only
while the current checkpoint is waiting for confirmation.

## PR comment lifecycle

1. `tf apply <folders>` is recorded as `accepted` in the durable audit comment
   (see [docs/GITHUB_WEBHOOK.md](GITHUB_WEBHOOK.md)). The request comment is
   not deleted yet.
2. Intent creation posts the intent comment with `tf <action> confirm <token>`.
   It opens with the summary table of folders, accounts and change counts, then the
   confirmation command. Deleted and replaced resource names stay in a collapsed section.
   The comment also carries a fenced JSON block with `intent_id`,
   `confirm_token`, `expires_at`, `pipeline`, and `step` inside the collapsed
   **Machine-readable confirmation** section so automation can read the token as
   a field (see the machine-readable intent block in
   [docs/PIPELINES.md](PIPELINES.md)). Its command context links to the
   still-live request comment.
3. `tf apply confirm <token>` is recorded as `accepted` with the token redacted.
   `confirm_handler` consumes the token but deletes nothing on success.
   The prompt then becomes the progress of the run, and its JSON block is gone.
4. The result replaces the progress in the same comment, with the requested command under
   it. Only then does the render handler delete the request and confirmation comments by id
   and sweep other bot-authored comments that still contain the spent token.
5. If confirmation fails for the current intent, the prompt itself turns into the refusal,
   and the request and confirmation comments are deleted afterwards. A prompt that a run
   already uses is never changed by a second confirmation. A token copied from
   another PR or submitted for the wrong action deletes only the failed
   confirmation comment.

Early mutation failures (before or during confirmation) go through `RenderPipelineFailure`.
That step shows the failure first and then deletes the pending comments of its own run, for read-only runs too. Pending comments and
apply or destroy failures of other runs stay, and so do the comments of people. The mutation start input initializes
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

User-facing comments use **Execution ID** (the outer run id) in S3 paths and PR comments.
