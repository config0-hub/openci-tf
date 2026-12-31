# openci-tf

Safe-path CI for Terraform/OpenTofu in GitHub pull requests.

openci-tf runs authenticated `tf plan <folder-or-csv>`, `tf plan pipeline <name>`,
`tf drift pipeline <name>`, and `tf report` commands from pull request comments
against registered repositories and AWS accounts. It can also plan the changed
folders when a pull request is opened or pushed to
([automatic plans](docs/GITHUB_WEBHOOK.md#automatic-plans)). Every command is recorded in a
durable audit comment on the PR; invalid commands get a short help comment and
are removed. Read-only work runs through a readonly execution lane; apply and
destroy require the separate gated flow documented in
[`docs/APPLY.md`](docs/APPLY.md). The command set and comment lifecycle are in
[`docs/GITHUB_WEBHOOK.md`](docs/GITHUB_WEBHOOK.md).

Start with [`docs/INSTALL.md`](docs/INSTALL.md) for deployment and
[`docs/API.md`](docs/API.md) for the core API.

## Run the Terraform console locally

Use Node 22, npm and just. From the checkout root, load your existing
short-lived AWS credentials into the environment (`AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` for temporary credentials).
Use the region of your installed core API. Copy the installed `api_url` output
verbatim into `OPENCI_TF_API_BASE`. The default stage has no path suffix.
The signing role needs an entry in the [API caller policy](docs/API.md#caller-policy).
The console token is separate from the AWS credentials.

```bash
unset CONSOLE_MOCK_API VITE_CONSOLE_MOCK
export AWS_REGION='<API region>'
export OPENCI_TF_API_BASE='https://<api-id>.execute-api.<region>.amazonaws.com'
read -rsp 'Console token: ' CONSOLE_TOKEN && echo
export CONSOLE_TOKEN
just console-local
```

Open <http://127.0.0.1:8787> and enter the same token. The command installs
locked dependencies, builds the React client and Hono server, and listens on
loopback. Set `PORT` to change the port. Stop with Ctrl+C and run
`unset CONSOLE_TOKEN`. **`just console` deploys to AWS.** Use
`just console-local` for a local server. The local server sends real requests
to the configured API, including any run you explicitly submit.

### Check the console before a review

1. Open Runs. Compare a known run with its GitHub PR or API record. Expand
   Info, fold a repository and switch to List. Press `/` to search by folder,
   PR number, run ID or commit. Filters can narrow the API request by trigger
   ID and repository substring. Search and counts cover loaded records.
   Load older runs and checks follows the signed API cursor.
2. Open Drift. For each trigger, repository, account and folder, the filled
   tile shows the latest recorded check. Select an older tile and follow
   Latest drift check back. Failed, incomplete and missing results stay
   unknown. Use Refresh for new activity. Active runs poll every five seconds.
3. Open a run and compare its pinned SHA, folders and manifest with the API.
   View output reads a text or JSON artifact on demand when authorized.
   Plan binaries stay in storage. Apply and destroy stay on GitHub.
4. Use the phone menu to check the admin pages if the role has admin reads.
   New run supports plan, drift and report only. Reviewing the console
   requires no submission.

For a local check without AWS, run
`CONSOLE_MOCK_API=1 CONSOLE_TOKEN=local-console-token just console-local`
and sign in with `local-console-token`. Only the local development server
can serve these fixtures. The [offline design](docs/console-preview/README.md)
is a separate simulation. The [production source](frontend/README.md) uses
the authenticated API and ships no preview data.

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
