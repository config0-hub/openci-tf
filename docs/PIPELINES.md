# Pipelines

A pipeline is an ordered list of Terraform folders in one repository. Each folder
still owns its own `.openci_tf/config.yaml`. Pipelines only choose folder order; they
are not a workflow engine.

## Define a pipeline

Create `.openci_tf/pipelines/<name>.yaml`. The file path without `.yaml` is the
pipeline name.

```yaml
# .openci_tf/pipelines/data/primary.yaml -> data/primary
steps:
  - folder: infra/vpc
  - parallel:
      - folder: infra/rds
      - folder: infra/ec2
```

A step is one `folder` or a `parallel` group. The plan preview keeps the listed
folder order. A destroy preview reverses the steps and keeps the listed order
within each group. The registry stores the step number for each folder.
In the example above, the plan records steps 1, 2, 2, and the plan preview shows
1/2, 2/2, 2/2. Apply and destroy count [one folder at a time](#apply-and-destroy-checkpoints)
instead. `tf apply pipeline <name> step 3` is `infra/ec2`. Destroy reverses every
folder, so `tf destroy pipeline <name> step 1` is `infra/ec2` and step 2 is `infra/rds`.

Limits and rejects:

- maximum 20 folders per pipeline
- the same folder cannot appear twice
- nested `pipeline:` references are rejected
- every folder must exist and contain `.openci_tf/config.yaml`
- names may use letters, numbers, `_`, `.`, `/`, and `-`; `all`, absolute paths,
  and `..` are rejected

## Blast radius

Pipelines can affect many folders and accounts. The safeguards below are mandatory:

- preview the whole pipeline before apply or destroy (`tf plan pipeline` / `tf plan --destroy pipeline`)
- pin one plan and use one confirmation token per folder checkpoint
- stop if a required plan is missing or a gate, confirmation, apply or destroy step, or registry write fails
- destroy folders in reverse apply order

## PR comment syntax

- `tf plan pipeline <name>`
- `tf plan --destroy pipeline <name>`
- `tf drift pipeline <name>`
- `tf apply pipeline <name> [step <n>]`
- `tf apply confirm <token>`
- `tf destroy pipeline <name> [step <n>]`
- `tf destroy confirm <token>`

`tf report pipeline <name>` is not supported.

Both pipeline previews run Terraform plan for every folder. They skip tfsec and
Infracost. One PR comment shows the steps in pipeline order and uses the same five-column
folder summary table as single-folder plans where the preview lists folders, names what each folder
deletes or replaces, and keeps each plan one click away. Plan text that does not match
the manifest of its run is not shown, and its result reads as unknown. A regular single-folder `tf plan` includes security and cost analysis.

For `tf drift pipeline` runs, each folder's result and the folder
counts use the verified `drift_detected` result. Terraform and OpenTofu exit with 0
for ✅ `no drift`, 2 for ⚠️ `drift found` and 1 for ❌ `failed`. Execution failure
takes precedence. Missing or invalid evidence cannot establish a clean result and
appears as ❔ `result unknown` unless the run failed. The plan text can show zero
resource changes even when drift was detected. A drift check changes nothing, and
openci-tf does not repair drift.

Plan results show planned changes, not drift. In a pipeline preview each step reads
like this:

```markdown
- Step 1/2 · 📝 `infra/vpc`: 3 to create
- Step 2/2 · ⚠️ `infra/db`: 1 to replace
```

A preview must fit in one GitHub comment. The totals, the line of each step and the
warnings always stay. When a preview is too long, the plan texts give way first, then
the names of deleted and replaced resources, and then the text of plan checks. The comment says
how many folders it leaves out. For missing names and plan texts it also names the run whose
files hold the full plans.

The preview does not suggest the next `tf apply` or `tf destroy` command. It only shows each
folder's plan result in pipeline order and the notes that explain how pipeline steps are
numbered. Recorded checkpoint progress is read for mutation gates and for failure comments of
individual steps, not repeated as operational advice inside the preview.

When a step's checkpoint succeeded on this pull request head, its own mutation comment
still names the exact `tf apply pipeline <name> step <n>` or destroy equivalent. If a later
repeat of that step stops, read that failure comment before planning again. Registry rows keep
the last confirmed success even when a newer stopped run exists, so a fresh
`tf plan pipeline <name>` preview alone does not reveal an undone repeat.

A step whose plan text has no usable totals reads `change totals unknown`, and the
title counts it as a folder without a result. See
[result comments](GITHUB_WEBHOOK.md#result-comments) for the wording.

Read-only runs (`plan`, `plan --destroy`, `drift`) validate the whole pipeline,
lock every folder up front, then start all folders together, each in its own
execution, up to `run_folder_max_concurrency` at a time (default 40).
Two pipeline folders that share a state file can now compete for its lock.
If one folder fails, the run fails even when the other folders succeed.
The other folders finish and show their own results.

### Folder plan options

For both single folders and pipelines, put native plan options in the folder's
`extra_flags`, one argument per list item. For example, to use a variable file
and wait for a busy state lock, add the following to `.openci_tf/config.yaml`.

```yaml
extra_flags:
  - -var-file=prod.tfvars
  - -lock-timeout=2m
```

OpenCI reserves `-destroy`, `-refresh-only`, `-detailed-exitcode`, `-state` and
`-out`. It rejects options that turn off refresh or locking, or request help
or version output. These checks include double-dash forms. SSM dotenv files
cannot set `TF_CLI_ARGS` or its command-specific variants. The runner clears
inherited `TF_CLI_ARGS*` before invoking either CLI. `TF_VAR_*` inputs still work.

Use `tf plan --destroy` for a destroy preview. An ordinary plan can still
delete a resource removed from configuration or replace one with `-replace`.
Review those changes in the saved plan before confirming apply.

## Apply and destroy checkpoints

Apply visits one folder per checkpoint in listed order. A parallel pair takes
two checkpoints. Destroy visits the folders in reverse order.

Standalone checkpoint apply and destroy always use CodeBuild. Config0 add-on
checkpoints use the executor the integration chose for that approved plan (Lambda
or CodeBuild). Folder `execution_target` does not override that choice. See
[Installation mode and mutation executors](APPLY.md#installation-mode-and-mutation-executors).

Each checkpoint needs fresh plans for its own folder and every folder after it
in that order. All must come from one plan run. From checkpoint 2 onward, the
previous checkpoint must have succeeded with the same pipeline definition.
The current folder's plan must have been created after that checkpoint finished.

Without policy rules, a failed run can still supply these plans. For example,
after applying A, plan A, B, C and D again. If only A fails, you can confirm
checkpoint 2 for B.

A plain apply checks only the folders it names. You can name one folder or a
list. If B, C and D have fresh plans from one run, you can confirm `tf apply B`
or `tf apply B,C,D` without applying A first.

Apply order:

1. Plan first, with `tf plan pipeline X`. The apply command does not plan.
2. `tf apply pipeline X` starts checkpoint 1 (first folder in apply order).
   openci-tf checks all the plans. If the checks pass, it pins the first
   folder's plan and posts `tf apply confirm <token>`.
3. After `tf apply confirm <token>`, the prompt becomes the comment of that run. Its result lists
   every step confirmed so far. If the run stops instead, its comment says why, and the comments
   of earlier steps keep their results. If another checkpoint remains, run `tf plan pipeline X` again.
4. Review the new result, then post `tf apply pipeline X step 2` and confirm
   with its new token. Repeat for each remaining checkpoint.

Destroy uses the same checkpoint model in reverse flattened order:

1. Preview with `tf plan --destroy pipeline X`.
2. `tf destroy pipeline X` starts at the last folder in apply order.
3. After `tf destroy confirm <token>` succeeds, run `tf plan --destroy pipeline X`
   again if another checkpoint remains.
4. Review the result, then post `tf destroy pipeline X step 2` and confirm
   with its new token. Repeat for each remaining checkpoint.

Post each command in a separate comment. Planning just the next folder can
leave the remaining folders with plans from different runs.

### Machine-readable intent block

Every intent comment (the one carrying the confirmation token) ends with a
fenced JSON block so automation can parse the token instead of scraping prose.
The human-readable text stays; the block is additive:

````markdown
## Confirm this apply: pipeline `data/primary` step 2 of 3, `infra/vpc`
<!-- openci-tf:intent action:apply token:a1b2c3d4 -->

| Folder | Account | Changes |
|--------|---------|---------|
| `infra/vpc` | `123456789012` | **1 to delete, 1 to replace** ⚠️ |

**To confirm, post this command before 2023-11-14 22:23:20 UTC:**

```
tf apply confirm a1b2c3d4
```

Requested by sample-requester. Commit `aaaaaaa`.

<details>
<summary>Resource changes and pins</summary>

- ⚠️ `infra/vpc` in account `123456789012`: **1 to delete, 1 to replace**
  - To delete: `aws_sqs_queue.jobs`
  - To replace: `aws_instance.web`
  - Plan from run `1786000000000.abc12345`, state target `s3://...`

</details>

```json
{"intent_id": "intent-0011223344556677", "confirm_token": "a1b2c3d4", "expires_at": 1700000600, "pipeline": "data/primary", "step": 2}
```
````

- `intent_id` — non-secret identifier minted with the intent record
- `confirm_token` — the single-use confirmation token (same value as the prose command)
- `expires_at` — epoch seconds when the token expires, the same second as the time in the prompt
- `pipeline` / `step` — the pipeline name and 1-based checkpoint index; both
  `null` for non-pipeline (ad hoc folder) intents

The `json` block is the contract for automation, and its fields are unchanged. Other text of the
prompt can change. The title was `## tf apply intent created` in older releases. The block goes away when the
run starts, because the same comment then shows the run. See
[how to read the outcome from automation](APPLY.md#read-the-outcome-from-automation).
The second line is hidden on GitHub. It was visible text in older releases, and
openci-tf still accepts a confirmation of such a prompt.

Locks are held only for the current apply or destroy checkpoint. Each step is its own run with
[its own comment](APPLY.md#submission-acknowledgement-and-the-comment-of-a-run). The command audit
comment stays apart from them.

Deploying a release that changes pipeline checkpoint registry keys leaves in-flight
multi-step pipelines fail-closed: checkpoints recorded under the prior key are not
visible, so the next step is rejected until the pipeline restarts from step 1.

## User-visible errors

Common messages are:

- `unknown pipeline: <name>`
- `invalid pipeline '<name>': <reason>`
- `report is not supported for pipelines`
- `multi-folder destroy is not supported; use tf destroy pipeline <name> for ordered destroy`
- `pipeline step must be an integer >= 1`
- `pipeline <name> step <n> is out of range; step_count=<count>`
- `pipeline <name> step <n> requires a completed apply of step <n-1> first`
- `pipeline <name> step <n> requires a completed destroy of step <n-1> first`
- `pipeline <name> changed since step <n-1> was applied; restart from step 1`
- `pipeline <name> changed since step <n-1> was destroyed; restart from step 1`
- `no fresh plan — run tf plan pipeline <name> first`
- `no fresh plan — run tf plan <folders> first`, for an apply without a pipeline. Plan all its folders
  in one run.
- `plan predates prior pipeline checkpoint — create a fresh plan with tf plan pipeline <name>`

If another run holds a folder, the comment reads `Plan not started ⏭️` or `Apply not started ⏭️`. It
names the folder, and the other run when that is recorded.

For destroy, the recovery command is `tf plan --destroy pipeline <name>`.

Pipeline `plan`, `plan --destroy`, and `drift` runs start only from pull request
comments on a registered repository. There is no separate HTTP route for starting
runs.

## Out of scope

Pipelines do not support scripts, environment variables, passing outputs between
steps, nested pipelines, per-step refs, read-only resume from a later step,
`report`, or automatic hidden approval between checkpoints.
