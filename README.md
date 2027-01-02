# openci-tf

Safe-path CI for Terraform/OpenTofu in GitHub pull requests.

openci-tf runs authenticated `tf plan <folder-or-csv>`, `tf plan pipeline <name>`,
`tf drift pipeline <name>`, and `tf report` commands from pull request comments
against registered repositories and AWS accounts. It can also plan the changed
folders when a pull request is opened or pushed to
([automatic plans](docs/GITHUB_WEBHOOK.md#automatic-plans)). Every command is recorded in a
durable audit comment on the PR; invalid commands get a short help comment and
are removed. Each read verb (`plan`, `plan_destroy`, `drift`, `report`) uses its
own outer Step Functions state machine; apply and destroy use separate intent,
confirm, and inner mutation lanes documented in [`docs/APPLY.md`](docs/APPLY.md).
Standalone confirmed apply and destroy always run on CodeBuild. Config0 add-on
installs honor the integration's per-mutation executor choice (Lambda or
CodeBuild) tied to each approved saved plan.
Terminal PR comments are published through a dedicated `openci-tf-github-pr`
delivery machine after results are persisted. The command set and comment
lifecycle are in [`docs/GITHUB_WEBHOOK.md`](docs/GITHUB_WEBHOOK.md). See
[`docs/ASCII-STRUCTURE.txt`](docs/ASCII-STRUCTURE.txt) for the full routing map.

Start with [`docs/INSTALL.md`](docs/INSTALL.md) for deployment and operator
commands. Runs are started from GitHub pull request comments and webhooks; see
[`docs/GITHUB_WEBHOOK.md`](docs/GITHUB_WEBHOOK.md).

## Saved plan checks

Put Rego v1 files in `.openci_tf/rules/` on the registered repository's default
branch to check every folder. Without that directory, checks are off. OPA reads
`show -json` as `input`. Define `data.openci.checks` as a collection of findings
with `name`, `status` (`warn` or `deny`), `message` and an optional `resource`
address. Use public explanations, never plan values. An empty collection passes.
A denial or a broken check fails the plan. When OPA locates a rule error, the
check, pull request comment and plan output name the file and line. For example:
`.openci_tf/rules/nested/guard.rego:4: unexpected closing brace`.
Diagnostics that could reveal plan values use a redacted message or the OPA error code.

If the parser rejects even one finding, the whole check fails, even for a `warn`.
Keep URLs containing `://`, `=`, braces and backticks out of rule messages.
The parser also rejects credential patterns such as `-----BEGIN`, `Bearer` followed
by a space, AWS access key IDs, GitHub tokens, `confirm` followed by a token, and
`authorization`, `secret`, `password`, `passwd`, `token` or `key` followed by a colon.

The check judges the plan the runner produced and does not protect against a malicious provider or module that the pull request brings in.

## License

Copyright © 2026 Config0, Inc.

Licensed under [AAGPL-3.0-or-later](LICENSE).