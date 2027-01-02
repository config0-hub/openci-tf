# openci-tf user stories

These stories describe the supported operator workflows and the expected external
behavior. They are product acceptance stories, not records of a specific test run.
Apply and destroy always require human confirmation through the gated token flow.

| Field | Meaning |
|-------|---------|
| Mutation risk | `none` = read-only lane; `intent` = posts token only; `confirmed` = poweruser after confirm |
| PR-visible | What appears in the GitHub PR comment thread |
| Artifacts | S3 manifest keys under `openci-tf/<repo>/<execution_id>/<folder>/` |
| Step Functions | Outer machine per verb (`openci-tf-plan`, `openci-tf-drift`, `openci-tf-apply-request`, `openci-tf-apply`, …) plus inner `openci-tf-run-folder*`; deferred comments use `openci-tf-github-pr` |
| CodeBuild | Standalone apply and destroy; integrated mutations when Config0 chose CodeBuild; read folders when `execution_target: codebuild` |
| Mutation executor | Standalone: CodeBuild only for apply and destroy. Config0 add-on: integration supplies Lambda or CodeBuild per confirmed mutation with the approved saved plan. Folder `execution_target` does not override. |
| Locks | Per-folder DynamoDB lock for the duration of validate-and-resolve through terminal finalize |
| Stop | Stopping the outer execution aborts before the next folder; EventBridge + `finalize-run` release locks on FAILED/TIMED_OUT/ABORTED |
| Replay | Webhook redelivery reuses the same idempotency key and does not start a second run |
| Checkpoint | Pipeline apply/destroy intents address one `step <n>` per confirmation token |

## US-01 — Plan one folder

| | |
|---|---|
| **Command** | `tf plan <folder>` |
| **Accounts** | Folder `account_alias` target using the readonly executor |
| **Preconditions** | PR open, non-fork, collaborator write/admin, pinned head SHA, folder lock free |
| **Mutation risk** | `none` |

Expected behavior:

- One folder comment is posted. Its title names the folder and the result, and a line under
  the result names the command and the commit.
- Deletions and replacements are listed first. The security result, the cost, and the next
  command follow when they are known.
- Plan output includes add/change/destroy counts and a bounded diff block.
- **Run details and files** links the Step Functions execution and the run files, and names
  the account.
- Artifacts include `manifest.json`, `init.out`, `validate.out`, `tf/plan.out`,
  and, for successful plans, the pinned binary plan plus checksum metadata.

## US-01a — Plan changed folders automatically

| | |
|---|---|
| **Command** | None. Opening the PR or pushing to it starts the plan |
| **Accounts** | Each changed folder's configured target account |
| **Preconditions** | Same as US-01, and `auto_plan` is on for the repository |
| **Mutation risk** | `none` |

Expected behavior:

- With folders A to E and a diff in B and E, only B and E are planned.
- Results use the comments of US-01, plus the summary list for several folders.
- A diff with no configured folder posts one "Plan skipped" comment.
- No row is added to the command audit comment.

## US-02 — Run all read-only folders

| | |
|---|---|
| **Command** | `tf report` or `tf plan <folder1>,<folder2>,...` |
| **Accounts** | Every discovered folder's configured target account (for `tf report`) or each listed folder's account |
| **Preconditions** | Same as US-01; `tf report` resolves all configured folders |
| **Mutation risk** | `none` |

Expected behavior:

- One folder comment is posted per folder.
- A final summary list is posted after folder comments complete.
- Its entries show plan counts, security, and cost outcomes only from authoritative
  artifacts. Planned changes are not labeled as drift.
- The outer Step Functions execution succeeds only when every required folder
  execution succeeds.

## US-03 — Apply one folder after plan and confirmation

| | |
|---|---|
| **Commands** | `tf plan <folder>` → `tf apply <folder>` → `tf apply confirm <token>` |
| **Accounts** | Target with `enable_apply`, folder `apply.allow: true`, and a poweruser role |
| **Preconditions** | Successful plan on the same PR head SHA; approved review if required; token within TTL |
| **Mutation risk** | `intent` before confirmation; `confirmed` after confirmation |

Expected behavior:

- The plan run creates the pinned `tf/plan.tfplan` artifact.
- `tf apply <folder>` creates an intent and posts a single-use confirmation token.
- Confirmation rechecks token, PR head SHA, and the pinned plan before starting
  the apply lane.
- The apply lane waits the configured grace period, then runs the pinned apply on the executor
  for the installation: CodeBuild on standalone (`tofu show` then `tofu apply` on the saved plan),
  or on config0 add-on whichever executor the integration chose for that approved plan.
- The terminal comment shows success or failure, and what the command recorded: the printed
  totals of a success, or the bounded error and the finished and unfinished resources of a failure.
- After a success or a failure, **Run details and files** has the target account, the source plan
  run ID, a CodeBuild link only when the folder ran on CodeBuild, and the links to the approved
  plan and the log when trusted records supply them. The Step Functions link is there even when
  they do not (see [Apply and destroy](APPLY.md#terminal-mutation-comment-structure)).
- Progress text names CodeBuild or Lambda to match the recorded executor. CodeBuild links allow
  stopping the mutation. Lambda progress states that an active mutation cannot be stopped.
- After a failure the comment asks for a new plan before another apply.
- The confirmation prompt becomes the progress and then the result, in one comment for the run.
- If another run holds the folder, the comment says that nothing started and who holds it.

## US-04 — Destroy one folder after destroy plan and confirmation

| | |
|---|---|
| **Commands** | `tf plan --destroy <folder>` → `tf destroy <folder>` → `tf destroy confirm <token>` |
| **Accounts** | Same gates as apply, with `destroy.allow: true` |
| **Preconditions** | Successful `plan_destroy` on the same PR head SHA; token within TTL |
| **Mutation risk** | `intent` before confirmation; `confirmed` after confirmation |

Expected behavior:

- The destroy plan writes `tf/destroy.plan.tfplan` and destroy-plan metadata.
- Destroy intent creation refuses stale, missing, or mismatched plans.
- Confirmation starts the destroy lane, which applies the pinned destroy plan on
  CodeBuild (standalone) or on the executor the integration chose (config0 add-on).
- The terminal comment shows the result, account, source plan run ID, and links as in US-03.
  The destroy log is linked as `destroy.out`, not printed.
- The prompt, the progress, and the result are one comment, as in US-03.

## US-05 — Block invalid or unauthorized commands

| | |
|---|---|
| **Commands** | Examples: apply without plan, fork PR comment, non-collaborator command, bad token, disallowed folder |
| **Preconditions** | A resolver, permission, token, lock, or configuration gate fails |
| **Mutation risk** | `none` |

Expected behavior:

- A clear failure comment explains the gate that failed.
- No mutation CodeBuild job starts for blocked commands.
- No success marker or complete mutation manifest is written.

## US-06 — Show execution links and account context

| | |
|---|---|
| **Commands** | Any accepted command |
| **Accounts** | Hub account for outer executions and CodeBuild; target account for folder credentials |
| **Mutation risk** | Depends on command |

Expected behavior:

- In-progress and terminal comments link to the relevant Step Functions execution.
- The comment of one applied or destroyed folder links to the CodeBuild build when that folder ran
  on CodeBuild. Lambda mutations omit a build link and may note that the mutation cannot be stopped.
- When a CodeBuild link is present, it names the hub account to switch to. The target account is
  named apart from it.
- The comment that collects the confirmed steps of a pipeline has no CodeBuild links.
- Registry rows, manifest paths, and PR comments agree on execution ID.

## US-07 — Plan all folders of a pipeline together

| | |
|---|---|
| **Command** | `tf plan pipeline <name>` |
| **Accounts** | Each step's configured folder target account |
| **Preconditions** | PR open, non-fork, collaborator write/admin, pinned head SHA, all pipeline folders lock free |
| **Mutation risk** | `none` |

Expected behavior:

- The outer execution starts all pipeline folders together, one execution per folder.
- The comment and the step numbers keep the pipeline order.
- Folder registry rows include a 1-based `step_index`.
- If a folder fails, the other folders finish and show their own results, and the run
  ends as failed.

## US-08 — Apply a pipeline one confirmed step at a time

| | |
|---|---|
| **Commands** | `tf plan pipeline <name>` → `tf apply pipeline <name> step <n>` → `tf apply confirm <token>` for each step |
| **Accounts** | Target accounts with `enable_apply`, folder `apply.allow: true`, and poweruser roles |
| **Preconditions** | Fresh successful plans on the same PR head SHA; approval gates satisfied; token within TTL |
| **Mutation risk** | `intent` per step; `confirmed` after each confirmation |

Expected behavior:

- Each step creates its own intent and confirmation token.
- Each step has its own comment, and its result also lists the steps confirmed before it.
- The result of a step shows the fresh-plan safety explanation only while a
  checkpoint is waiting for confirmation, not on terminal success or failure.
- No later step starts without its own confirmation.
- The final step reports pipeline completion.

## Summary table rules

The multi-folder summary is a list, and it is posted only for `report` and multi-folder runs.
Single-folder `plan_destroy` posts one folder comment only. Multi-folder destroy
plans derive their summary counts from `destroy.plan.out`. Drift runs count folders with and
without drift from the verified drift result.

The summary suggests an apply only for folders whose plan can be applied. With plan checks, that
needs a run in which every folder succeeded. Otherwise it suggests a new plan of the passing
folders. The single commands follow the rules in
[Result comments](GITHUB_WEBHOOK.md#result-comments).

## Report presentation

`tf report` posts two managed comment types:

- **Summary (`report-all`)**: `## Report of <n> folders` with the counts, then one list for each
  group: failed or unresolved folders, folders with deletions, replacements or serious findings,
  and other changes. Folders without changes are in a closed section at the end.
- **Per-folder (`report`)**: a title with the folder and its changes, then the deletions and
  replacements, the security result and the cost, the next command, the plan, and the closed
  sections for findings, cost and **Run details and files**.

The findings and cost sections show native `tfsec.output` and `infracost.output` text.
**Run details and files** lists only files that exist for the run, linked through authenticated
AWS Console shortcuts when Identity Center is configured, and the Step Functions link when
present. CodeBuild links appear only for apply and destroy.
