# GitHub control token

The default openci-tf GitHub control credential is a **fine-grained personal access
token (PAT)**. A standalone install can use
[your own GitHub App](#use-your-own-github-app-instead) instead. Either one is
stored in SSM Parameter Store as a KMS-encrypted SecureString. Use a PAT whose
repository access is limited to **Only selected repositories**, selecting
only each repository registered with openci-tf. Do not use a broad classic `repo`
token for the control plane when fine-grained PATs support these endpoints.

## Exact minimum fine-grained repository permissions

Select these repository permissions for every registered repository:

| Fine-grained permission | Access | Why openci-tf needs it |
| --- | --- | --- |
| Metadata | Read | Repository metadata, PR/repository checks, and collaborator permission lookup. |
| Contents | Read and write | Pinned cloning and root-content checks; config0 add-on registration also writes a file on a throwaway probe branch. The repository must have initial content/default branch. |
| Pull requests | Read and write | PR list, metadata, and changed-files reads; config0 add-on registration also creates and closes a throwaway probe PR. |
| Issues | Read and write | Repository-wide and PR issue-comment list/create/update/delete. |

Do **not** select Administration unless GitHub changes the official endpoint
requirements. Current GitHub REST docs for "Get repository permissions for a
user" require repository Metadata read for fine-grained tokens; Administration
read is not required for openci-tf's collaborator-permission check.

Relevant GitHub REST permission references:

- Get a repository — Metadata read:
  <https://docs.github.com/rest/repos/repos#get-a-repository>
- Get and create or update repository content - Contents read/write:
  <https://docs.github.com/rest/repos/contents#get-repository-content> and
  <https://docs.github.com/rest/repos/contents#create-or-update-file-contents>
- List, get, create, and update pull requests, and list pull request files - Pull requests read/write:
  <https://docs.github.com/rest/pulls/pulls#list-pull-requests>,
  <https://docs.github.com/rest/pulls/pulls#get-a-pull-request>,
  <https://docs.github.com/rest/pulls/pulls#create-a-pull-request>,
  <https://docs.github.com/rest/pulls/pulls#update-a-pull-request>, and
  <https://docs.github.com/rest/pulls/pulls#list-pull-requests-files>
- List repository issue comments and list/create/update/delete issue comments — Issues read/write:
  <https://docs.github.com/rest/issues/comments>
- Get repository permissions for a user — Metadata read; no Administration
  permission requested:
  <https://docs.github.com/rest/collaborators/collaborators#get-repository-permissions-for-a-user>

## Credential boundaries

Keep these as three separate SSM/KMS-backed credentials:

1. **Webhook HMAC secret** — `/openci-tf/install/<project>/webhook_secret`; used
   only to verify GitHub webhook signatures.
2. **GitHub control token or App credential** — `/openci-tf/clone-token/<repo-token-name>`; used for
   GitHub repository/PR/comment APIs and pinned cloning for the registered repo.
3. **Private Terraform module token** — `/openci-tf/env/github/<owner>/<repo>`;
   injected only into encrypted `secrets.enc.json` for engine execution. This is
   separate from the control token and is not registered as
   `ssm_openci_tf_github_token`.

The first two are encrypted with the installation's foundation KMS key
(`alias/<project>-foundation`). Only the controller roles that use them can decrypt
them, and [the executor roles are denied both](EXECUTOR_ROLES.md#controller-credentials).
A credential stored before the foundation exists uses the default SSM key. The add-on
install moves it during registration. For a standalone install, run
`just protect-controller-secrets` after `just register-repo`.

## Installation and registration

1. Create the fine-grained PAT in GitHub with **Only selected repositories** and
   the permission table above.
2. Store it from a file or stdin; never pass the token value as an argv argument:

   ```sh
   just install-github-control-token --repo ORG/REPO --token-file ./github-control-token.txt
   # or: pass token on stdin
   printf '%s' "$GITHUB_CONTROL_TOKEN" | just install-github-control-token --repo ORG/REPO --token-file -
   ```

3. Register the repo through the path used by the installation:

   - `just install --mode config0-addon` reads the token from the default
     `/openci-tf/clone-token/ORG-REPO-control` path. Before activating settings
     or a webhook, it creates a throwaway branch and file, opens and closes a
     throwaway PR, posts a comment, then deletes the branch. This mandatory
     mutation probe verifies the Contents, Pull requests, and Issues write
     permissions in the table above.
   - The standalone `just register-repo` command is the legacy registration
     path. It runs the bounded read-only capability verifier below and writes
     the DynamoDB row only if that verifier passes:

   ```sh
   just register-repo \
     --trigger-id my-repo \
     --repo-name ORG/REPO \
     --git-url https://github.com/ORG/REPO.git \
     --webhook-secret-ssm /openci-tf/install/openci-tf/webhook_secret \
     --github-token-ssm /openci-tf/clone-token/ORG-REPO-control \
     --github-capability-collaborator KNOWN-DIRECT-COLLABORATOR \
     --github-capability-pr-number 123 \
     --upstream-urls-json '{"terraform:1.10.5":"https://releases.hashicorp.com/terraform/1.10.5/terraform_1.10.5_linux_amd64.zip","tofu:1.10.6":"https://github.com/opentofu/opentofu/releases/download/v1.10.6/tofu_1.10.6_linux_amd64.tar.gz","tfsec:1.28.10":"https://github.com/aquasecurity/tfsec/releases/download/v1.28.10/tfsec_1.28.10_linux_amd64.tar.gz","infracost:0.10.39":"https://github.com/infracost/infracost/releases/download/v0.10.39/infracost-linux-amd64.tar.gz"}'
   ```

`upstream_urls` keys are exact `binary:version` values. The scan tools
(`tfsec:1.28.10`, `infracost:0.10.39`) are pinned by sha256 and need a URL for
`plan` and `report`. A folder may name any tofu or terraform version from 1.10
on (`tf_runtime`). A runtime key here is optional and wins when present;
without one the runtime downloads from its own release (the OpenTofu GitHub
release or `releases.hashicorp.com`). Either way the archive is checked against
the `<binary>_<version>_SHA256SUMS` file of that same release, and a missing
file, a missing entry or a mismatch fails the run. Existing rows with a bare
`terraform` or `tofu` key are accepted only when resolving one version of that
binary.

The standalone verifier uses only `GET` endpoints. Required registration checks validate
authenticated access (`/user`, or `/app` for a GitHub App), repository metadata, root contents, repository PR listing
(`state=all&per_page=1`), repository-wide issue comments (`per_page=1`), and
collaborator-permission lookup. A 404 from the contents endpoint is fail-loud;
initialize the repository/default branch before registration. A 404 from
collaborator permission lookup is also fail-loud. By default the collaborator
check uses the authenticated token owner's login; if the token owner is not a
direct collaborator, pass one known direct collaborator with
`--github-capability-collaborator`. The username is validated before URL path
interpolation.

`--github-capability-pr-number` is optional because repository registration often
precedes PRs. When supplied, it additionally verifies exact PR metadata,
changed-files, and that PR's issue comments. It is not required for normal registration.
The standalone verifier never creates, updates, deletes comments, or changes
repository settings. Therefore it cannot prove the write permissions required by
the config0 add-on registration probe; use the full permission table for add-on
installs. On the standalone path, a missing Issues write permission fails loud on
the first real PR comment attempt with a bounded non-secret GitHub API error.
There is no public skip or break-glass flag for either registration check.

## Use your own GitHub App instead

This is optional and for standalone installs. You create and own the App. There is
no shared or hosted openci-tf App. The config0 add-on keeps using a PAT, and its
registration refuses an App credential.

With an App, comments come from `<app-slug>[bot]` instead of a person, and no
long-lived token exists. openci-tf stores the App's private key in the same SSM
parameter that would hold the PAT. Each Lambda step that calls GitHub or clones the
repository signs a JWT that lasts under ten minutes and gets a new
[installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app).
That token expires after an hour, reaches only the registered repository, and is
limited to Metadata read, Contents read, Issues write and Pull requests write. The
private key and the token never enter the Terraform job, its encrypted secrets or
the run input. Logs and errors do not print them.

1. [Register a GitHub App](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app)
   in your account or organization. Give it these repository permissions.

   | App permission | Access | Why openci-tf needs it |
   | --- | --- | --- |
   | Metadata | Read | Repository checks and collaborator permission lookup. |
   | Contents | Read | Pinned cloning. |
   | Pull requests | Read and write | PR metadata, changed files, reviews and PR comments. |
   | Issues | Read and write | PR comment list, create, update and delete. |
   | Webhooks | Read and write | Only for `just create-webhook`. Leave it out if you create the webhook by hand. |

   Clear **Active** under Webhook. openci-tf uses a
   [repository webhook](GITHUB_WEBHOOK.md), because its URL names one registration.
   An App webhook beside it would deliver each event twice and start two runs.
2. Generate a private key and install the App on the repository. Note the App ID
   from the App's settings page and the installation ID, the number at the end of the
   installation's settings URL.
3. Store the credential. The key is read from the file, never from an argument.

   ```sh
   just install-github-app --repo ORG/REPO --app-id 123456 \
     --installation-id 7890123 --private-key-file ./my-app.private-key.pem
   ```

   This writes `/openci-tf/clone-token/ORG-REPO-control` and replaces a PAT stored
   there. The command checks that the key can sign before it writes. Delete the
   downloaded key file afterwards.
4. Register the repository with the same `just register-repo` command as above. An App
   is not a collaborator, so `--github-capability-collaborator` is required. Then run
   `just create-webhook` with the same `--github-token-ssm` path.

Store one credential per repository, even when the App is installed on several. Each
names its repository, and registration refuses one that names another.

To switch a registered repository from a PAT to an App, run steps 1 to 4. An existing
webhook stays valid, so skip `just create-webhook`. Comments that the PAT's owner
posted stay as they are, because openci-tf only replaces comments of its own login. A
pipeline that is part way through continues in a new comment. A confirmation prompt
that was open at the switch still works and stays on the pull request afterwards. To
switch back, run `just install-github-control-token`. To rotate the key, generate a new
one, repeat step 3, then delete the old key in GitHub.

Deploy this release before you store an App credential. An older Lambda image would send
the stored text to GitHub as if it were a token. [Private module access](PRIVATE_MODULE_AUTH.md)
is separate and does not use the App.

## Rotation

1. Create a replacement fine-grained PAT with the same selected repository and
   permissions.
2. Overwrite the same SSM SecureString path using `just install-github-control-token`.
3. Re-run `just register-repo ... --github-capability-pr-number <existing-pr>` to
   validate read capabilities before the next PR comment.
4. Revoke the old PAT in GitHub.

### Replace a standalone webhook secret

The controller reads the secret from the parameter named in each registration. That name
can differ from the default, and several registrations can share one. Use hub credentials
and the install's region.

1. List the parameter each registration uses.

   ```sh
   export AWS_REGION=<install-region> AWS_DEFAULT_REGION=<install-region>
   aws dynamodb query --region "$AWS_REGION" --table-name <project>-settings \
     --key-condition-expression 'pk = :pk' \
     --expression-attribute-values '{":pk":{"S":"repo"}}' \
     --query 'Items[].[webhook_secret_ssm.S, repo_name.S, sk.S]' --output table
   ```

   The last column is the trigger ID, which ends the webhook's URL. Do steps 2 to 5 once
   for each parameter name.
2. Generate the new value in a private file.

   ```sh
   secret_file="$(mktemp)"
   openssl rand -hex 32 | tr -d '\n' >"$secret_file"
   ```

3. Store it under the registered name. For `/openci-tf/install/<project>/webhook_secret`:

   ```sh
   just config set-stdin webhook_secret <"$secret_file"
   ```

   `just config` cannot write any other name with the foundation key. For those, run:

   ```sh
   aws ssm put-parameter --region "$AWS_REGION" --name '<registered-name>' \
     --type SecureString --key-id alias/<project>-foundation \
     --value "file://$secret_file" --overwrite
   ```

   This prints the new version. Version 1 means the name was mistyped and a new parameter
   was created. Delete that one and use the registered name.
4. In GitHub, set the value from the file as the secret of every webhook whose registration
   uses this name. Then run `rm -f "$secret_file"`.
5. Send a new event to each webhook, for example by commenting `tf plan <folder>` on a pull
   request. Its response under Recent Deliveries must not be `401`.

From step 3 until a webhook has the new value, its deliveries are refused with `401`. Do
not rely on redelivering them. Once the values match, post the command again. For a missed
automatic plan, comment `tf plan <folder>`.

### Move an existing install

Installs from before the foundation key was used for these credentials need this once.
Use hub credentials and keep the order. Every step is safe to repeat.

1. Run `just deploy`. It lets the controller roles decrypt with the foundation key and
   denies the readonly executor. For the add-on, run `just install --mode config0-addon`
   instead. It also updates the poweruser role and moves the credentials of the
   repository it registers.
2. Standalone only: if the hub account has the poweruser role, run
   `just target-create-aws-poweruser <hub-account-id>`. It has its own state, so step 1
   does not update it. Skip this for the add-on, whose deploy owns that role.
3. Run `just protect-controller-secrets`. It re-encrypts the GitHub credential and
   webhook secret of every registered repository. The values stay the same, so nothing
   has to be registered again. It stops before any change when step 1 or 2 is missing.
4. Replace each credential. SSM keeps older versions of a parameter under their old key,
   so moving the current value does not protect a value stored earlier.
   - **PAT or App key:** follow [Rotation](#rotation), or repeat
     [step 3 of the App setup](#use-your-own-github-app-instead). Then revoke the old PAT
     or delete the old App key in GitHub.
   - **Webhook secret, standalone:** follow
     [Replace a standalone webhook secret](#replace-a-standalone-webhook-secret).
   - **Webhook secret, add-on:** delete the
     `/openci-tf/install/<project>/webhook_secret` parameter and run
     `just install --mode config0-addon` again. Registration generates a new secret and
     updates that one webhook. Deliveries sent in between are refused. If other
     registrations use the same parameter, follow the standalone steps instead.

Do not go back to an earlier release after step 3. Its webhook role cannot decrypt the
moved values. If you must, store the credentials again with that release's commands.
Removing the foundation key also makes them unreadable, so store them again after a
reinstall.

Token values must not appear in shell tracing, Terraform state, generated source,
logs, PR comments, or command lines. Runtime GitHub failures are intentionally
fail-loud and bounded; authorization headers are not included in user-visible
errors.
