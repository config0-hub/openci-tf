# GitHub webhook

For standalone installs, store the webhook HMAC secret in SSM, then run
`just create-webhook`. It calls `scripts/create_webhook.sh` with SSM paths for
the webhook secret and GitHub control token. If you use
[your own GitHub App](GITHUB_TOKEN.md#use-your-own-github-app-instead), it needs the
Webhooks write permission for this step, and its own webhook stays inactive. The endpoint is the deploy output plus
`/webhook/<trigger-id>`. Events are restricted to PR/comment activity and webhook
signatures are verified. Raw Terraform is fallback; the `just` recipe is
canonical. The recipe prints the new webhook's id. It never prints the secret or the
token, and it never passes them as arguments. If it reports `HTTP 422`, the repository
usually has a webhook with that URL already.

## Project name and webhook access

Use the default `openci-tf` project for new standalone and Config0 add-on
installs. The tenant's `engine_name` can differ. Repository registration
uses the installer's AWS credentials. Standalone `just verify` checks deployed
resources. Neither proves the webhook Lambda role can read its SSM parameters.

The shipped role allows `ssm:GetParameter` under `/<project>/*`. For example,
the `acme` project gets `/acme/*`, but the webhook reads
`/openci-tf/install/<project>/webhook_secret` to verify the signature and
`/openci-tf/clone-token/<repo-token-name>` to call GitHub. Both paths fall
outside that prefix. If either read fails, PR commands cannot start even
with the correct settings table and Region.

The control token path has a fixed prefix. Keep access repository-specific.
A shared grant could expose other repositories' tokens.

## Registration in config0-addon installs

`just install --mode config0-addon` registers the repository and webhook with
`install/register_repo.py` instead of the manual recipes above. It:

1. proves the control token first with a probe on a throwaway branch and
   pull request (push contents, open a PR, comment); the branch and PR are
   removed again even when the probe fails,
2. generates the webhook HMAC secret at
   `/openci-tf/install/<project>/webhook_secret` (reused when it already
   exists),
3. writes the repository settings row (trigger id, repo, token SSM path,
   pinned scan-tool download URLs) and the hub account alias, and
4. creates or reconciles the GitHub webhook against the deploy's
   `webhook_url`, recording the hook id at
   `/openci-tf/install/<project>/webhook_hook_id` so removal can delete the
   exact hook. An existing hook is matched by that recorded id first, then by
   its `config.url` (a URL that differs only by doubled slashes, as written by
   releases before 1.03, also matches) and patched to the current URL, events,
   and secret. A second hook is never created for the same trigger.

Repeating registration keeps required PR review for the same trigger and
repository, just as standalone `just register-repo` does. Both also keep the
[automatic plan setting](#automatic-plans). The add-on also
keeps apply and destroy disabled if you disabled them for the same hub alias
and account ID. See [registration defaults](INSTALL.md#after-install).

Nothing is activated before the probe passes. If webhook setup fails after
the settings writes, registration restores the previous rows and hook or
removes newly created ones before reporting the error.

## Automatic plans

When a pull request is opened, or someone pushes to it, openci-tf plans the
folders its diff touches. If a repository has folders A to E and the pull request
changes B and E, only B and E are planned. No comment is needed. The results
appear as the same pull request comments that `tf plan <folder-or-csv>` posts,
labelled "Automatic plan of changed folders" and "Started by a pull request event
from `<login>`".

A changed file belongs to the nearest parent folder with `.openci_tf/config.yaml`.
A change to the root `.openci_tf/config.yaml` plans every folder. A change to a
shared module outside the configured folders plans nothing by itself. If no
configured folder changed, one "Plan skipped" comment says so. Plans that are already on
the pull request, finished or still running, stay.

Automatic plans pass the same checks as comments. The event needs a valid
signature, the pull request must be open and come from the same repository, and
the person who opened it or pushed needs write or admin permission. The run is
pinned to the pushed commit. GitHub redelivering an event does not start a second
run. An event for a commit that is no longer the head is ignored, because the
newer push has its own event. No command is recorded in the audit comment.

An event can also arrive late, after someone has pushed the branch back to an older
commit. openci-tf ignores it when GitHub shows that the pull request changed after the
event, so the newer results stay in place. If GitHub shows another commit without that
proof, it may only be slow to show the push. The run then starts and checks the head
again. If the pushed commit is still not the head, the run plans nothing and posts a
configuration error. An event that names no commit or repository is refused with a `422`.

If a folder is still being planned when the next push arrives, its lock is held.
The new run reports that folder as skipped in a separate comment and does not queue it.
The comments of the first run stay, and its result appears when it ends. That result is
for the older commit, so comment `tf plan <folder>` when the first run ends. A pipeline command that shares
a folder with a running automatic plan is refused for the same reason.

A push by a bot such as Dependabot or another App is planned only if GitHub reports
write permission for that bot. Otherwise the delivery gets a `403` and the pull
request gets no comment. GitHub does not resend a delivery that failed with a `502`.
In both cases a collaborator can comment `tf plan <folder>`, or redeliver a failed
event from the webhook's settings page.

An automatic plan is an ordinary saved plan. `tf apply <folder>` can use it under the
same [gates and confirmation](APPLY.md).

### Turn automatic plans on or off

The setting belongs to one registered repository. Run one of these with hub credentials.

```sh
just repo-set-auto-plan <trigger-id> on
just repo-set-auto-plan <trigger-id> off
```

It takes effect on the next event. Comment commands work either way. While it is
off, pull request events return `200 {"reason": "auto_plan_disabled"}`.

| Registration | Automatic plans |
| --- | --- |
| New repository with standalone `just register-repo` | On |
| New repository with the config0 add-on | Off |
| Either one, with `--auto-plan on` or `--auto-plan off` | As given |
| Registering the same repository and trigger ID again | Keeps the setting |
| Row written before this setting existed | Off until you turn it on |

The add-on defaults to off because Config0 already plans through its own marker
pull request and explicit plan commands. A second automatic plan would compete
for the same folder locks and comments.

Upgrading to this release changes nothing for registered repositories,
standalone or add-on. Their rows have no setting, so pull request events still
start nothing. Registering them again records the setting as off. Run
`just repo-set-auto-plan <trigger-id> on` for each repository that should plan
automatically. The webhook already subscribes to pull request events.

## Command set

These issue comments start work on an open, non-fork pull request from a
collaborator with write or admin permission:

- `tf plan <folder-or-csv>` and `tf plan --destroy <folder-or-csv>`
- `tf plan pipeline <name>` and `tf plan --destroy pipeline <name>`
- `tf drift pipeline <name>`
- `tf report` (all folders; folder targets are rejected)
- `tf apply <folder-or-csv>` or `tf apply pipeline <name> [step <n>]`
- `tf destroy <folder>` or `tf destroy pipeline <name> [step <n>]`
- `tf apply confirm <token>` or `tf destroy confirm <token>`
  (see [Apply and destroy](APPLY.md))

Bare `tf plan`, `tf plan all`, bare or folder-targeted `tf drift`, and
`tf report <folder>` are rejected. Comments that do not start with `tf` are
ignored with no PR comment.

## Outer routing and GitHub delivery

The webhook Lambda (`openci-tf-trigger-stepf`) picks exactly one outer state
machine from the parsed command. Names use the hub `project_name` (default
`openci-tf`):

| Comment or automatic plan | Outer state machine |
| --- | --- |
| `tf plan …`, PR open/sync plan | `openci-tf-plan` |
| `tf plan --destroy …` | `openci-tf-plan-destroy` |
| `tf drift pipeline …` | `openci-tf-drift` |
| `tf report` | `openci-tf-report` |
| `tf apply …` (not confirm) | `openci-tf-apply-request` |
| `tf destroy …` (not confirm) | `openci-tf-destroy-request` |
| `tf apply confirm <token>` | `openci-tf-apply` |
| `tf destroy confirm <token>` | `openci-tf-destroy` |

Read and intent-request outers render with `defer_github_publication`, persist
registry rows and comment bodies, then start `openci-tf-github-pr` with
`publish_pending_github_pr`. Confirmed apply and destroy follow the same
delivery path after terminal render. A transient GitHub error retries inside
`openci-tf-github-pr` without re-running folder work.

Folder locks are taken during validate-and-resolve and released when the outer
run finalizes. Stopping the outer Step Functions execution in the AWS console
aborts work that has not started, including the grace wait before the next
folder. It does not roll back Terraform changes already made.

On **standalone**, confirmed apply and destroy always use CodeBuild; a folder
already sent to CodeBuild keeps running until the build finishes or you stop it
in the CodeBuild console. On **config0 add-on**, a folder sent to CodeBuild
behaves the same way. A folder already on the execution engine Lambda cannot be
stopped from GitHub or by stopping the outer execution; wait for the result or
inspect the engine execution.

When an outer execution ends FAILED, TIMED_OUT, or ABORTED, an EventBridge rule
invokes `finalize-run` so registry state and locks recover even if GitHub never
received a comment.

Webhook redelivery uses the GitHub delivery id in the idempotency key, so the
same event does not start two runs and does not move a confirmed apply to another
executor. A synchronize replay for a newer head is a separate delivery with its
own key. Automatic plans that arrive after the PR head moved may plan nothing
and post a configuration error instead of replacing newer results.

## Result comments

Plan, drift, and destroy-plan results use one layout. A multi-folder run opens with a
markdown table: **Folder**, **Setup**, **Plan** (or **Drift**), **Security**, and **Cost**.
Every folder appears in that one table. Plan totals use `✅ +add ~change -destroy` or
`✅ no changes`. Drift rows use `✅ clean` or `❌ drift`.

Each folder comment is one closed disclosure. Its summary line repeats the table cells.
Inside, blockquoted nested disclosures hold setup, plan diff, security output, cost output,
and execution links, in that order. Details stay closed by default.

```markdown
| Folder | Setup | Plan | Security | Cost |
|--------|-------|------|----------|------|
| `infra/vpc` | ✅ | +2 ~0 -1 | 🛑 HIGH · 1 finding | $12.50/mo |
```

- `❔` means totals, drift, security, or cost evidence is missing or invalid. It never means clean.
- A setup failure leaves the plan or drift column as `—`.
- A folder held by another run is `⏭️ blocked` in the table. A run that cannot start names the folder and the other run in one line.
- Deletions and replacements still appear inside the plan disclosure when the plan text lists them.

A `tf report` summary keeps attention-first grouping with the same five-column table shape.
The skip notice and the shared summary of a run that skipped folders are separate comments. They
never replace the progress or the results of the other run. When the holding run posts the result
of the same action and commit, the notice for that folder goes. It does not matter which of the two
runs ends first. The shared summary table then shows that folder's verified result and a link to the
holder's comment instead of `⏭️ blocked`. Rows for folders this run actually executed stay as they
were. When every skipped row is answered that way and none of the linked results belong to this run,
the whole shared summary comment is removed.

A notice stays in these cases:

- It is about another commit, because that commit has no result yet. openci-tf compares the full commit,
  which a hidden line of each result, notice and list holds.
- Your command is newer than the result. The command asked for a new plan, so the notice says to ask again.
- The other run ended before the first comment of this run, and openci-tf could not read which run held the folder.
- The comment comes from a release without the hidden line.

The next run of the same kind that starts the folder also removes its notice.

If an apply or destroy of the folder is turned off, the comment says so first and shows no command
for it:

```markdown
**Review only:** openci-tf refuses an apply of this folder, because `apply.allow: true` is not set in its `.openci_tf/config.yaml`.
```

The other reasons are that the account does not allow apply or destroy, or has no role for them. A
pipeline preview says it when one of its folders is turned off, because then the whole pipeline is
refused. The comment shows the settings at the time of the plan. The
[checks of an apply](APPLY.md#ask-if-tree-step-1) read them again.

If openci-tf cannot read those recorded settings, the comment says **Settings not read**. It shows no apply or
destroy command, because it does not know whether the settings refuse it. Plan again to see it. The plan itself
is not affected, and nothing about who or what may be applied changes.

Apply and destroy results use a short title, one table with **Folder**, **Approved plan**, and
**Apply** or **Destroy**, then closed disclosures for the approved plan, the apply or destroy
evidence, and **Details** (execution links, pinned plan metadata, and file links).

A failed folder shows every recorded error with its file and line, up to 16, and says how many are
left out.

The **Next** line shows a command only when the webhook accepts it and it means exactly that
action on exactly those folders. Some folders cannot be named on their own in a command: `all`,
`pipeline`, `confirm` for an apply or destroy, and a path with a space or a comma. For these the
comment says to plan, and then apply or destroy, through a pipeline that lists only that folder. A
longer pipeline would start with its other folders. No command or pipeline can name a path with a
backslash. A command that is too long to show is described in words.

With plan checks, a plan counts for an apply or destroy only when its whole run
succeeded. If another folder failed, was denied, or was skipped, the comments of the passing
folders ask for a new plan of those folders first. Without plan checks, a folder that succeeded
can be applied even when another folder of its run failed. The list of a run with several
folders names the plan check that denied a folder.

A plan of up to 25 lines is shown openly. A longer one is one click away. The plan is a
GitHub `diff` block. Two characters are added in front of each native line, because
GitHub colors a line by its first character:

| Color | Lines |
| --- | --- |
| Red `-` | Deleted resources and fields, and both replacement orders |
| Green `+` | Created resources and fields |
| Orange `!` | Updates in place |
| None | Data reads, moves, unchanged lines, and text inside embedded files |

Refresh progress, the symbol legend, and advice about local plan files are left out.
Values are redacted before the plan is cut. A GitHub comment is limited, so a large
plan shows its totals first, then deletions and replacements, then what still fits.
The comment says what is not shown. The full plan is linked under **Run details and
files**.

If a run stops early, openci-tf posts one failure comment and deletes the pending
comments of that run. The next read-only run that fails replaces that comment. Failure
comments of an apply or destroy [stay](APPLY.md#terminal-mutation-comment-structure).

## Durable audit comment

Every `tf` comment from an authorized user is recorded in one bot comment per
pull request before anything else happens. The comment carries the hidden marker
`<!-- comment_object_id: <repo>:::pr-<n>::commands-run -->`, a usage line, and a table
of `| Time | Command | Status |` rows. Status is `accepted` or `not supported`.
Each row ends with a hidden `<!-- d:<github-delivery-id> -->` so a redelivered
webhook does not append a second row. Command cells are truncated at 200
characters with a `[truncated sha256:<prefix>]` suffix; the table keeps at most
200 rows and the body stays under 60,000 characters by dropping the oldest rows.
Confirm tokens are written as `confirm <redacted>`.

Writes to the comment are serialized per PR with a 60 second DynamoDB lock in
the locks table (`audit_lock` in `src/platform/aws`); contention retries for
about five seconds. If any `accepted` or `not supported` row cannot be written,
the webhook returns `502` and starts no run.

## Rejected commands and closed or unreadable pull requests

A `tf` comment with invalid syntax or invalid run-request fields gets a `not
supported` row and a transient help comment listing the accepted forms. For
syntax errors the help includes the grammar reason without quoting the input. After 10
seconds the help comment and the user's comment are deleted; the response is
`200 {"reason": "invalid_command"}`. If the audit row or help comment cannot be
written, the webhook returns `502`, deletes nothing, and starts no run.

A `tf` comment on a closed or merged pull request, on a pull request whose state
is missing, or on one GitHub answers with `403` or `404` gets a `not supported`
row, a short "ignored" comment, and the user's comment is deleted. The response
is `200 {"reason": "pull_request_not_open"}`. If the audit row or ignored
comment cannot be written, the webhook returns `502`, deletes nothing, and starts
no run. Other GitHub or SSM errors while reading the pull request return `502`.

## Command comment cleanup

For read-lane commands the user's comment is deleted right after the audit row
exists. For `apply` and `destroy` the request and confirmation comments
stay on the PR until the result is there. The prompt is the comment that becomes the
result, so it stays. The render
handler then deletes those exact comment ids and sweeps only other bot-authored
comments that still contain the spent `confirm <token>`. Human comments are
never deleted by content match. Result comments name the triggering command under the
result, with the token redacted. They also name who requested and who confirmed it when
that was recorded, without `@`.

The webhook secret is separate from the GitHub control PAT and any private-module
execution token:

- webhook HMAC secret: `/openci-tf/install/<project>/webhook_secret`
- GitHub control PAT or App credential: `/openci-tf/clone-token/<repo-token-name>`
- private-module dotenv token: `/openci-tf/env/github/<owner>/<repo>`

See [docs/GITHUB_TOKEN.md](GITHUB_TOKEN.md) for the required repository-scoped
fine-grained PAT permissions and the read-only registration verifier.

## Private repositories only

openci-tf is meant for private repositories. On a public repository, anyone can
comment on a pull request. The webhook handler still enforces several checks
before it starts a run:

- Webhook signatures are verified (`verify_signature` in
  `src/services/webhook/validate.py`; rejected with `401` when invalid).
- Pull requests from forks are refused (`403` when the head repo differs from
  the base repo).
- Commands from users without sufficient collaborator permission are refused.
  The handler calls GitHub's collaborator permission API, then
  `can_trigger` in `src/domain/authorization.py`, which allows only
  `write` or `admin` permission levels.

Those gates limit who can trigger work, but they do not stop drive-by comments
on a public repo. Like Atlantis, openci-tf should not be pointed at a public
repository.
