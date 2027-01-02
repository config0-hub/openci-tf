# Design

| Trigger | Stored `action` | Outer Step Function (default project `openci-tf`) | Inner Step Function | Target role |
|---------|-----------------|---------------------------------------------------|---------------------|-------------|
| `tf plan …`, automatic plan | `plan` | `openci-tf-plan` | `openci-tf-run-folder` | `openci-tf-executor-readonly` |
| `tf plan --destroy …` | `plan_destroy` | `openci-tf-plan-destroy` | `openci-tf-run-folder` | readonly |
| `tf drift pipeline …` | `drift` | `openci-tf-drift` | `openci-tf-run-folder` | readonly |
| `tf report` | `report` | `openci-tf-report` | `openci-tf-run-folder` | readonly |
| `tf apply …` (intent) | `apply` | `openci-tf-apply-request` | (intent gate only) | n/a |
| `tf destroy …` (intent) | `destroy` | `openci-tf-destroy-request` | (intent gate only) | n/a |
| `tf apply confirm <token>` | `apply` | `openci-tf-apply` | `openci-tf-run-folder-apply` | poweruser |
| `tf destroy confirm <token>` | `destroy` | `openci-tf-destroy` | `openci-tf-run-folder-destroy` | poweruser |
| Deferred GitHub delivery | (from registry) | `openci-tf-github-pr` | n/a | n/a |

Confirmed **apply** and **destroy** on the inner mutation machines submit
CodeBuild only when `install_mode` is `standalone` (default). When
`install_mode` is `config0-addon`, each confirmed mutation uses the executor
the integration records with the approved saved plan (Lambda via engine init or
CodeBuild). OpenCI-TF does not hardcode Lambda for integrated mutations, infer
the executor from folder settings or deadlines, or fall back between services.
Integrated deploy wiring sets `OPENCI_TF_INSTALL_MODE` and
`OPENCI_TF_WORKER_TIMEOUT_SECONDS` on apply and destroy prepare Lambdas from the
deployed engine worker timeout. Folder `execution_target` still routes read jobs
only.

`openci-tf` is a safe-path GitHub PR automation service. Authentication requires a
collaborator with write or admin permission, a pinned PR head SHA, and a non-fork
pull request. The webhook starts runs for
[supported PR comments](GITHUB_WEBHOOK.md#command-set). When the repository's
`auto_plan` setting is on, opening a PR or pushing to it also
[plans the changed folders](GITHUB_WEBHOOK.md#automatic-plans). That run uses the
`affected` folder mode, which validate-and-resolve turns into folders from the
diff of the pinned head.

- `tf plan [--destroy] <folder-or-csv>` previews changes to selected folders.
  Use `tf plan [--destroy] pipeline <name>` for a pipeline.
  `tf drift pipeline <name>` checks a pipeline. `tf report` covers all folders.
- `tf apply <folder-or-csv>` and `tf destroy <folder>` request an intent.
  For pipelines, use `tf apply pipeline <name> [step <n>]` or
  `tf destroy pipeline <name> [step <n>]`.
- Only `tf apply confirm <token>` or `tf destroy confirm <token>` can start
  the matching mutation. See [Apply and destroy](APPLY.md) for the checks.

Every `tf` comment is first written to one durable audit comment per PR
(hidden marker `comment_object_id: <repo>:::pr-<n>::commands-run`, `accepted` or
`not supported` rows keyed by GitHub delivery id, 200 rows and 60,000
characters at most, confirm tokens redacted). The write is serialized by a
60 second per-PR lock in the locks table, and an accepted row that cannot be
written stops the run with `502`. Invalid syntax gets a transient help comment
that is deleted with the user's comment after 10 seconds; closed, merged, or
unreadable (403/404) pull requests get a short ignore comment. Read-lane user
comments are deleted once acknowledged; apply/destroy request and
confirmation comments are deleted only by the terminal render. The confirmation
prompt becomes the progress and the result of its run. Stale token
sweeps touch bot-authored comments only. See GITHUB_WEBHOOK.md.

Each read verb (`plan`, `plan_destroy`, `drift`, `report`) and each apply/destroy
intent request runs on its own outer Step Functions state machine. Confirmed
apply and destroy keep dedicated outer machines. Job completion defers GitHub
PR publication (`defer_github_publication`); a separate `github-pr` machine
retries delivery from durable registry state without re-running folders.

The outer workflow resolves folders, renders in-progress placeholders, applies
locks, starts a bounded-concurrency Map, persists terminal outcomes, and may
start asynchronous GitHub delivery. Each webhook invocation derives a unique `run_id` from GitHub delivery
or comment identity so synchronize replays and distinct comments never reuse S3
execution keys. `PollDone` rejects done markers that predate engine submission.

The inner run-folder state machine prepares and submits a job, polls its done
marker and collects the result. A folder can retry once with a fresh execution
ID if credentials expire before dispatch or the service rejects the first
request for expired credentials. The retry role reads the run registry's
`run#` partition for metadata and records attempt zero before attempt one.
The plan pin and absolute deadline stay unchanged.

Resolution acquires the folder lock once under the attempt-zero execution ID.
After a retry, both PR and registry-only rendering release that original holder
with a conditional delete. The result and failure evidence identify attempt
one. After acceptance, use that attempt's submission time and done marker for
recovery. A late cleanup cannot release a subsequent run's lock.

Read jobs also get that single retry after a terminal credential failure.
The SDK sends each init invocation once. If Lambda explicitly rejects a read
invocation with HTTP 429 `TooManyRequestsException` before the handler runs,
the caller can repeat it after 1, 2 and 4 seconds. Each send checks the same
absolute deadline and reuses the package, trigger ID and done marker. The
submission time belongs to the accepted request. A timeout, lost response,
5xx or handler error stops submission.

If the marker reader loses its connection or its credentials expire, all
lanes keep polling the original execution until the existing deadline.
A failed apply or destroy can already have changed resources. Neither a lost
acknowledgement nor expiry text in a failed step starts a new mutation. If the
outcome is uncertain, check the original engine execution, marker and target
state before repeating the change.

Within the existing 256 KiB marker limit, a failed CodeBuild fallback retains
its failure class and omits the build environment, even when the build itself
succeeded. For other engine errors over 2,000 characters, the summary retains
a known timeout or SOPS failure class or reports a generic engine failure.

Step Functions caps serialized state at 262,144 bytes. The outer post-Map soft
budget stays at 261,000 bytes, leaving 1,144 bytes of hard-limit headroom. A
256-character repository name serializes the fifty-folder worst failure shape to
261,706 bytes, so the repository-name cap is 251 characters. At 251 characters
the same shape serializes to 260,951 bytes; at 252 it serializes to 261,102
bytes and violates the soft budget.

Engine submissions use the eight-field SimplePayload contract: `trigger_id`,
`s3_package_uri`, `sops_type`, `sops_path`, `commands_b64`, `done_endpoint`,
`execution_target`, and `timeout_seconds`. The package contains only SOPS-encrypted `secrets.enc.json`;
responses are bounded summaries and S3 artifact pointers. Every terminal error
path uses one recursive redaction-and-bounding policy before manifest/registry
persistence, Step Functions output, or PR rendering. Raw permitted engine output
stays behind its S3 pointer; compact diagnostics are limited by string, field,
collection-count, and nesting-depth bounds.

For `plan` and `report`, the encrypted package also carries presigned PUT URLs
for an immutable binary plan object under the existing tmp bucket's `plans/`
prefix. Keys include repository, pinned SHA, account, folder, execution id, and
attempt; user-controlled path components are slugged plus SHA-256-suffixed so
path traversal and folder/repo slug collisions cannot merge prefixes. The plan
object, checksum sidecar, and bounded metadata sidecar use the bucket's existing
SSE-KMS encryption and the `plans/` lifecycle rule expires them after two days.
The renderer reads only the small metadata sidecar to show the controlled S3
pointer, expiry, and checksum. It never fetches the binary plan through the text
artifact reader or emits a presigned/public download URL. If the plan expires,
create a fresh plan before requesting apply or destroy.

Private Terraform module credentials use hub SSM dotenv parameters documented in
PRIVATE_MODULE_AUTH.md.

Settings store `repo` and `account` row types under `pk`/`sk`; locks use their own
TTL-backed table. See [Installation](INSTALL.md) and the [justfile](../justfile)
for operator commands.
