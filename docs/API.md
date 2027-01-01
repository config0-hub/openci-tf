# openci-tf Core API

AWS IAM-authenticated HTTP routes on the existing API Gateway stage complement the public GitHub webhook route.

## Routes

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/runs` | AWS IAM | Create async run (202 + `run_id`) |
| `GET` | `/runs?trigger_id=&repo=` | AWS IAM | List recent authorized runs (bounded pagination) |
| `GET` | `/runs/{run_id}` | AWS IAM | Get one run |
| `GET` | `/runs/{run_id}/folders` | AWS IAM | List folder executions |
| `GET` | `/runs/{run_id}/folders/{folder}/manifest` | AWS IAM | Manifest JSON |
| `GET` | `/runs/{run_id}/folders/{folder}/artifacts?name=` | AWS IAM | Bounded inline artifact or presigned plan URL |
| `GET` | `/runs/{run_id}/folders/{folder}/artifacts?view=plan` | AWS IAM | Redacted plan text and its before and after values |
| `GET` | `/repos` | AWS IAM | List repository registrations |
| `GET` | `/accounts` | AWS IAM | List stored account targets |
| `GET` | `/locks` | AWS IAM | List active folder locks |
| `GET` | `/gates` | AWS IAM | Read the account scope and latest pinned folder settings |

GitHub webhook ingress remains `POST /webhook/{trigger_id}` with HMAC verification.
All four admin reference routes require the caller policy's `admin` read class in
addition to API Gateway IAM authorization. The routes are read-only.

## Create run body

Explicit folder run:

```json
{
  "trigger_id": "registered-trigger-id",
  "commit_hash": "40-character-pinned-sha",
  "action": "plan",
  "folder_mode": "explicit",
  "folders": ["infra/example"],
  "idempotency_key": "stable-key-min-8-chars",
  "notification_target": {"type": "registry"}
}
```

Pipeline run:

```json
{
  "trigger_id": "registered-trigger-id",
  "commit_hash": "40-character-pinned-sha",
  "action": "drift",
  "pipeline": "data/primary",
  "idempotency_key": "stable-key-min-8-chars",
  "notification_target": {"type": "registry"}
}
```

`folder_mode` is `all` or `explicit` for service/API callers. For pipeline runs,
`pipeline` is mutually exclusive with `folders`; `folder_mode` may be omitted or
set to `pipeline`. API callers can create `plan`, `drift`, and `report` runs, but
`report` is not supported for pipelines. GitHub webhook ingress uses `explicit`
folder selection from `tf plan <folder-or-csv>` and
`tf plan --destroy <folder-or-csv>`, `all` from bare `tf report`, and `pipeline`
from `tf plan pipeline <name>`, `tf plan --destroy pipeline <name>`, and
`tf drift pipeline <name>`. [Automatic plans](GITHUB_WEBHOOK.md#automatic-plans)
use `affected`, which API callers cannot request. Folder-targeted or bare `tf drift` is only available
through the API. Every accepted or rejected `tf` comment is recorded in the
durable audit comment described in [docs/GITHUB_WEBHOOK.md](GITHUB_WEBHOOK.md).

## Retention

Run-registry items carry `expire_ttl` epoch seconds. Default retention is **90 days** (installer-configurable via `RUN_HISTORY_RETENTION_DAYS` on Lambdas). DynamoDB TTL deletes asynchronously; API reads hide expired items when `expire_ttl <= now`.

## Example (SigV4)

```bash
just api-create-run registered-trigger-id 0123456789abcdef0123456789abcdef01234567 run-key-1 infra/example
just api-create-run registered-trigger-id 0123456789abcdef0123456789abcdef01234567 run-key-2 "" data/primary drift
just api-get-run run-123
```

Use `just api-list-runs registered-trigger-id` for bounded history queries. The
`api-create-run` positional arguments are `trigger_id sha idempotency_key [folder]
[pipeline] [action]`; use an empty folder argument (`""`) before `pipeline`.

`GET /runs/{run_id}` returns the stored run record. Pipeline runs include
`pipeline` and, after pinned checkout resolution, `step_count`. Non-pipeline runs
omit both fields. `GET /runs/{run_id}/folders` returns one row per folder with a
1-based `step_index`; non-pipeline folder rows report `step_index: 1`.

A run started from GitHub can include these logins. Each is the account whose
repository permission the webhook handler checked:

- `requested_by` posted the command. With `request_source: "pull_request"` it opened
  or pushed to the pull request that started an automatic plan.
- `confirmed_by` posted the confirmation of an apply or destroy. `requested_by` then
  names who posted the original request.

They are absent on API runs, on older runs, and when GitHub sent no usable login.
The pull request author is never used instead.

A run that stopped before any folder started can include
`failure: {"stage": "resolve", "summary": "..."}` with the redacted reason.
For an AWS, GitHub, Git or YAML error the reason is a fixed sentence, never the original message.
For an apply or destroy the console then shows "Not started" and says that the run changed nothing. Without
that stage, or with a folder row, it does not claim so.

`GET /runs` accepts an optional `trigger_id`, optional case-insensitive `repo`
substring filter, `limit`, and `cursor`. When `trigger_id` is omitted, the API
merges only the trigger partitions named in the verified caller policy. Action
filtering also happens server-side from that policy. Results are globally ordered
newest-first by the immutable registry creation key; `cursor` is one stable
boundary across that merged result space. Page size defaults to 25 and is clamped
to 1–100. Invalid cursors are rejected before DynamoDB I/O.

Callers with the `mutation_history` read class also receive
[apply and destroy runs](#apply-and-destroy-history), and the answer then includes
`"mutation_history": true`. Without that field the list leaves those runs out. It
does not mean that there were none.

A page can be short or empty when a trigger reaches its evaluation budget.
Follow the returned cursor until it is absent.

A run can outlive its stored files. Manifest and artifact reads return 404 for
a confirmed missing key. An S3 read denial returns 403 with an artifact
unavailable message because storage may also deny reads of expired files.
Caller policy denials keep their own 403 messages.

## Drift result

Run and folder registry responses can include `drift_detected: true|false` for
`drift` procedures. Collect reads and strictly validates the SHA-bound
`drift.json` object; it does not infer drift from the requested action. A folder
field is absent when no authoritative drift artifact was observed. The run field
is `true` when any folder authoritatively detected drift, `false` only when every
folder has an authoritative false result, and absent when the aggregate is
unknown. Consumers must treat an absent field as an unknown drift result.

Pull request comments keep plan results and drift results apart. Comments of `plan`,
`plan_destroy`, and `report` runs say what the plan would do, such as
`1 to delete, 1 to replace, 2 to create`, or `no resource changes`. Deletions and
replacements are separate only when the plan text lists every change. Otherwise the
comment gives the printed totals, such as `2 to destroy, replacements included`.
Totals that cannot be read appear as `change totals unknown`. Only `drift` runs say
`drift found` or `no drift`, from the verified `drift_detected` result, or
`result unknown` without one. Do not read plan counts as drift detection. See
[result comments](GITHUB_WEBHOOK.md#result-comments) for the format.

Terminal execution status has precedence over the drift result: a failed or
`infrastructure_error` run remains failed even if one completed folder recorded
`drift_detected: true`. Consumers should classify failure first, then drift, then
ordinary success. Classify each folder row by its own status. A failed folder
does not change the result of a folder that succeeded.

## Plan summary

Rows from `GET /runs/{run_id}/folders` can include a summary of the plan for
`plan`, `drift`, and `report` runs:

```json
{
  "plan_counts": {"add": 1, "change": 0, "destroy": 1},
  "resource_changes": [
    {"address": "data.aws_ami.base", "action": "read"},
    {"address": "aws_instance.web", "action": "replace"}
  ]
}
```

Collect builds it once from the plan text, after checking the text against the
SHA-256 in the manifest. Listing folders does not read the plan again.

- `plan_counts` holds the totals Terraform or OpenTofu printed. A replacement
  counts once in `add` and once in `destroy`.
- `resource_changes` lists each address with the action `create`, `update`,
  `delete`, `replace`, or `read`. A `read` is in none of the totals.
- `resource_changes_truncated: true` means the list is incomplete. It holds at
  most 4,096 bytes, and unrecognized plan wording also sets the field. A longer
  list keeps deletions and replacements before other changes, in plan order. Even
  so, use `plan_counts.destroy` to tell whether an incomplete list lacks one.
- When an address holds what looks like a credential, all its string instance keys
  appear as `["***"]`, so two rows can show the same address. The API applies this
  again on every read, because a row can be older than the present rules.

The summary is a snapshot from when Collect read the plan. It stays in the row when
the plan text later expires or can no longer be read, so stored counts do not prove
that the [plan view](#plan-details) still works. They also do not depend on the
access of the caller, who can receive `plan_counts` without access to the plan text.

An absent field means unknown, never zero. Both are absent when the folder did
not succeed, or when its plan text was missing, expired, or failed the checksum at
collection. They are also absent when the plan has only output, import, move, or forget
changes, because the totals cannot show that work. `resource_changes` alone is
absent when the list does not agree with the totals. An empty list means the plan
has no resource changes.

In a drift run the summary shows what applying the code would do now. Only
`drift_detected` says whether drift was found, and it can be `true` when the totals
are zero or absent.

Resource addresses come from the plan text. Callers without the `text` artifact
class receive `plan_counts` but not the two `resource_changes` fields.

## Plan details

`GET /runs/{run_id}/folders/{folder}/artifacts?view=plan` opens the plan of one
folder of a `plan`, `drift`, or `report` run. Send no `name`. It needs the `text`
artifact class. The manifest digest, size, type, checksum and expiry checks are the
same as for other artifacts, and the answer never holds the saved plan or state.

```json
{
  "view": "plan",
  "artifact": "tf/plan.out",
  "expires_at": "2099-01-01T00:00:00Z",
  "first_line": 1,
  "next_line": 812,
  "text": "...",
  "plan_counts": {"add": 1, "change": 0, "destroy": 1},
  "changes": [
    {
      "address": "aws_instance.web",
      "action": "replace",
      "replace_order": "delete_then_create",
      "fields": [
        {"path": "ami", "change": "update", "before": "\"ami-1\"", "after": "\"ami-2\"", "forces_replacement": true},
        {"path": "id", "change": "update", "before": "\"i-1\"", "unknown_after_apply": true},
        {"path": "admin_password", "change": "update", "sensitive": true}
      ]
    }
  ]
}
```

- `text` holds at most 64 KiB of whole lines. Ask again with `line=<next_line>` until
  `next_line` is absent. Only the first page has `plan_counts` and `changes`. Lines
  are counted after redaction. A longer single line ends in `... (line cut)`.
- `action` can also be `import`, `move`, or `forget`, which are in no total.
- `replace_order` is `delete_then_create` or `create_then_delete`. `reason` is the
  explanation in parentheses. Both are present only when the tool printed them.
- `change` is `add`, `remove`, or `update`. `before` and `after` are the printed
  literals, so strings keep their quotes. Members of a list have a path ending in `[]`.
- `multiline` marks a value with several lines or more than 500 characters. Read it
  in `text`.
- `fields_omitted` and `changes_omitted` count what is missing. A change lists at
  most 100 fields, and all changes together at most 128 KiB.
  Deletions and replacements come before other changes when that limit cuts the
  list, and lose their fields before they are left out. The order stays that of the plan.
- An absent `changes` means the plan could not be read, for example after a failed
  plan. An empty list means no resource changes.

`text` and `changes` show `***` for known credential formats and for values that a
name gives away:

- The name contains a word such as `password`, `token` or `secret`, or has `PASS` or
  `PWD` as a part, such as `DB_PASS` or `DB_PWD`. `PWD` alone is the shell's current
  directory and stays visible, and so do names such as `secret_arn` and `token_ttl`.
  In a database connection string such as `Server=db;Uid=app;Pwd=***`, `Pwd` is a password.
- The value belongs to an attribute, an assignment such as `DB_PASS=a,b`, a flag such
  as `--password`, or the next element of a list after that flag.
- The name and the value are neighbors in one record, such as
  `{"name": "DB_PASS", "value": "***"}`, or the `name:` and `value:` lines of one YAML
  list item. Other records stay visible.

Some text does not show where a secret ends or whether it is one. These parts stay visible:

- What follows a space in a value without quotes, as in `DB_PASS=a b` or `DB_PASS: a b`.
- What follows a comma when it looks like other fields, as in `DB_PASS=a, size=5` or
  `DB_PASS=a,size=5,zone=b`. In `DB_PASS=a,size=5` all of it is hidden.
- A list element after `"--password"` that looks like another flag, such as `"--verbose"`
  or `"-v"`, and a value that starts with a dash and has no quotes, as in `--password -x`.
- `name:` and `value:` without quotes in YAML on one line, such as
  `{name: DB_PASS, value: x}`, or in a string that shows its line ends as `\n`.
- A flag and its value without quotes on two lines of a YAML list.
- The later lines of a quoted value that stands inside another quoted text, as in
  `sh -c "run --password 'a` with its end on the next line.
- `Pwd` with a path such as `/work`, when only names such as `Host`, `User` or `Uid` stand
  beside it. A shell prints its directory the same way.

This is a safety net and not a guarantee. A secret under an ordinary name, or in a
layout that is not listed here, cannot be recognized. Mark such variables as
`sensitive` in Terraform or OpenTofu.

## Saved plan check results

When a repository uses [saved plan checks](../README.md#saved-plan-checks), its folder
rows can include `checks`. Each has a `kind`, `name`, `status`, `message` and
`rules_commit`, and a finding can add a `resource` address:

```json
{
  "checks": [
    {
      "kind": "opa",
      "name": "protected-bucket",
      "status": "deny",
      "message": "This bucket must not be deleted.",
      "resource": "aws_s3_bucket.logs[\"example\"]",
      "rules_commit": "0123456789abcdef0123456789abcdef01234567"
    }
  ]
}
```

Every caller who can read the repository's runs receives all of these fields,
including instance keys in `resource`. The `text` artifact class is not required. The
authors of the rules choose the name, message and address, so use public explanations
and keep plan values and other sensitive data out of them. The check parser rejects
some credential patterns, but it cannot recognize every secret.

## Outcome evidence

A failed folder row can include where the tool reported the error:

```json
{
  "failure_details": {
    "stage": "validate",
    "summary": "Unsupported argument",
    "detail": "An argument named \"size\" is not expected here.",
    "address": "aws_instance.web",
    "file": "main.tf",
    "line": 12,
    "error_count": 1
  }
}
```

`stage` is `init`, `validate`, `plan`, `show`, `apply`, or `destroy`. `stage` and
`error_count`, the number of errors the tool printed, are always present. Callers
with the `text` artifact class also always receive `summary`. Other callers do not
receive `summary`, `detail` or `address`, because an error title can name resources
too. They receive only `stage`, `error_count`, `file` and `line`. When the whole field is absent, use `outcome.error`.

`outcome.error` and the `failure_reason` of a manifest can repeat a line that the
tool printed. Callers without the `text` artifact class receive them only when
openci-tf wrote the reason itself, such as `step failed with exit code 1`. A missing
artifact is named without the output of the step. Any other reason reads
`The folder failed. Your access does not include the error text.`

The API checks a stored manifest against its digest first, and then hides secrets
and withheld text in `failure_reason`. `manifest_sha256` identifies the stored
manifest. Do not expect the digest of a changed answer to match it.

## Apply and destroy history

Callers with the `mutation_history` read class can read recorded apply and destroy
runs through `GET /runs`, `GET /runs/{run_id}` and `GET /runs/{run_id}/folders`.
Other callers receive 403 for such a run. The class is read-only. Nobody can request,
confirm or start an apply or destroy through this API. `POST /runs` still refuses
both actions, and the manifest, artifact and plan routes still refuse these runs to
every caller. Destroy previews stay closed on every route.

One apply on a pull request is two runs with the same `action`. `phase` tells them
apart:

- `request` is the run of the `tf apply` or `tf destroy` command that asks for a
  confirmation. It changes no infrastructure. `succeeded` means that the request was
  handled, not that anything was applied.
- `confirmation` is the run that a posted confirmation started. It can still stop
  before any folder starts. Only a folder row shows that a folder was reached.
- When `phase` is absent, the record does not show which of the two it is.

```json
{
  "run_id": "run-456",
  "action": "destroy",
  "phase": "confirmation",
  "status": "failed",
  "requested_by": "octocat",
  "confirmed_by": "hubot",
  "notification_target": {"type": "github_pr", "pr_number": 12}
}
```

These answers hold a fixed list of fields. They leave out storage locations, execution
identifiers and comment identifiers. Confirmation tokens are never part of them.

A folder row can include `apply_result`. It is read from the output of the apply
itself, never from the plan:

```json
{
  "apply_result": {
    "totals": {"add": 0, "change": 0, "destroy": 2},
    "completed": {"create": 0, "update": 0, "delete": 2},
    "operations": [
      {"address": "aws_instance.web", "action": "delete", "status": "completed"}
    ],
    "operations_truncated": true
  }
}
```

`totals` are the printed totals, and `completed` counts the finished operations.
Each operation is `completed`, `failed`, or `uncertain`. An uncertain operation
started and has no printed result, so it may have changed the resource.
`operations_truncated` is present only on a cut list. Callers without the `text`
artifact class receive the totals and counts, but no `operations`.

An absent `apply_result`, `totals`, `completed` or `operations` means that the value
is unknown or withheld. It never means zero.

## Unmerged apply warning

A folder row of a pull request's `plan`, `report`, `drift`, or `plan_destroy` run
can include `unmerged_apply`. It names another pull request that made the latest
successful apply to the same Terraform state and that GitHub did not report as
merged when the run finished:

```json
{
  "unmerged_apply": {
    "pr_number": 12,
    "applied_at": 1786352460,
    "pr_state": "open",
    "checked_at": 1786360000,
    "title": "Add job queue",
    "author": "sample-author"
  }
}
```

- `pr_state` is `open`, `closed` (without merging), or `unknown` when GitHub gave
  no usable answer. `unknown` does not mean unmerged.
- `title` and `author` are untrusted GitHub text and can be absent. `author`
  opened the pull request. It is not the
  account that applied, which that run records as `confirmed_by`.
  Recognized secrets in `title` are replaced with `***` before it is stored, and
  again when the API reads it.
- Every caller who can read the repository's runs receives the whole field, with
  the earlier pull request's number, title and author. The `text` artifact class
  is not required, because none of it comes from the plan text.
- The field is a snapshot. It does not change when the pull request merges later.

An absent field means no warning was recorded. It does not prove there is no
overlap. See [the limits](APPLY.md#another-pull-request-applied-to-the-same-state).

## Admin reference reads

`GET /repos`, `GET /accounts`, `GET /locks`, and `GET /gates` accept `limit`
and `cursor` using the same bounded convention as `GET /runs`. Page size
defaults to 25 and is clamped to 1–100. A response includes `cursor` only when
another DynamoDB page exists.

`GET /repos` returns one truthful projection per stored `pk=repo` registration
row. `trigger_ids` is therefore a singleton list for each row; the API does not
merge rows that could carry different approval policies:

```json
{"repos":[{"repo_name":"org/repo","trigger_ids":["repo-prod"],"require_approval":true}]}
```

`GET /accounts` exposes the account alias, account ID, and the role name that is
actually stored in each `pk=account` row:

```json
{"accounts":[{"alias":"production","account_id":"123456789012","role_name":"openci-tf-executor-readonly"}]}
```

Account rows do not store resolved hub or target role ARNs, so the API does not
fabricate them. It also deliberately omits stored `external_id` and optional
session TTL metadata because those authentication details are not part of the
console contract.

`GET /locks` reads the existing TTL table and returns only rows whose
`expires_at` epoch seconds are greater than the server's current time. DynamoDB
TTL deletion is asynchronous, so the query filters expiry and the adapter
checks it again before returning data:

```json
{"locks":[{"repo_name":"org/repo","folder":"infra/vpc","holder_execution_id":"run.abc.0","expires_at":1700000300}]}
```

`GET /gates` reports `enable_apply_scope: "per-account"`. The top-level
`enable_apply` field always returns `false` and says nothing about individual
accounts. Apply and destroy check the target account's `enable_apply` setting
and read each pinned checkout's
`.openci_tf/config.yaml` at PR intent time. Because there is no authoritative
central copy of those files, validation records a bounded projection of each
folder's parsed `apply` and `destroy` flags whenever a run observes a pinned
commit. One latest-observed row per repository/folder is retained in the run
registry:

```json
{
  "enable_apply": false,
  "enable_apply_scope": "per-account",
  "folders_source": "latest-run-observation",
  "folders": [{
    "repo_name": "org/repo",
    "folder": "infra/vpc",
    "trigger_id": "repo-prod",
    "run_id": "run-123",
    "source_sha": "0123456789abcdef0123456789abcdef01234567",
    "apply": true,
    "destroy": false,
    "observed_at": 1700000000
  }]
}
```

`folders_source: "latest-run-observation"` means exactly that: each row is the
newest pinned configuration this installation observed while validating a run,
not a claim about the repository's current branch contents. `source_sha`,
`run_id`, and `observed_at` identify where the row came from. Rows use run-history retention;
a folder with no retained observation is unavailable/unknown. An empty
`folders` page therefore never means that every folder opted out, and an absent
folder must not be rendered as `apply: false` or `destroy: false`.

## Caller policy

`api_caller_policy_json` remains keyed by canonical IAM role ARN. Existing run
permissions use `trigger_ids`, `actions`, `artifact_classes`, and
`binary_plan`. The optional `read_classes` list is empty by default:

- `"admin"` grants all four installation-wide, read-only reference routes.
- `"mutation_history"` grants the recorded [apply and destroy
  history](#apply-and-destroy-history) of the repositories in `trigger_ids`. Do not
  add `apply` or `destroy` to `actions`. The API refuses such a policy.

Deploy a version that knows `mutation_history` before you add it. An older version
rejects the whole policy.
The API rejects unknown read classes and checks this policy before reading a
table or runtime gate.

## Future apply contract (disabled)

API verbs remain `plan`, `drift`, and `report` only; PR apply and destroy use
the gated flow in [docs/APPLY.md](APPLY.md). A future human-controlled apply outside this API would need the exact `plan.tfplan` S3 URI from the manifest plus matching metadata, checksum, expiry, repository, pinned SHA, account, folder, attempt, and runtime verification before using the binary.
