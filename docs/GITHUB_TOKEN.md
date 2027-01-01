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
| Commit statuses | Read and write (optional) | Shows each plan as passed or failed [next to the merge button](#plan-results-next-to-the-merge-button). Everything else works without it. |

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
- Create a commit status - Commit statuses write, optional:
  <https://docs.github.com/en/rest/commits/statuses#create-a-commit-status>

## Plan results next to the merge button

With the optional **Commit statuses** permission, openci-tf sets one
[commit status](https://docs.github.com/en/rest/commits/statuses#create-a-commit-status)
for each planned folder. GitHub shows it in the merge box of the pull request, with the totals
and a link to the folder's comment when there is one.

| Command | Status name |
| --- | --- |
| `tf plan` and automatic plans | `openci-tf/plan: <folder>` |
| `tf plan --destroy` | `openci-tf/destroy-plan: <folder>` |

Plans of all folders and of a pipeline set the same names. Drift checks, reports, applies and destroys set none.

| State | Meaning |
| --- | --- |
| Success | The plan finished, its files were verified, its totals are known and no plan check blocks it. It can still delete or replace resources. The text says how many. |
| Failure | The plan failed, its AWS credentials expired or a plan check denied it. |
| Error | There is no proven result. The run stopped, a check gave no result, or the files or totals could not be verified. |

- The status belongs to the exact commit that was planned. A new push starts without one.
  Planning the same commit again replaces the status of that folder only.
- openci-tf never sets a pending status, because a run that is stopped by hand could not end it.
  While a plan runs, the merge box shows the last result of that commit, or nothing.
- A refused command, a configuration that does not resolve, and a folder that another run holds set no status.
  The comment says what happened. An earlier status of the same commit stays.
- A success says that this folder's plan passed. It approves nothing and does not replace
  [the checks before an apply](APPLY.md), which also need a fresh plan and a run that succeeded as a whole.

### Turn it on

- **PAT:** edit the token in GitHub, set **Commit statuses** to **Read and write**, and save. If an
  organization must approve the change, wait for that. The stored value stays the same.
- **GitHub App:** add **Commit statuses: Read and write** to the App, then accept the new permission on
  the installation. openci-tf requests a separate token for statuses that can do nothing else, so an
  App without the permission keeps working.

Then comment `tf plan <folder>` and look at the merge box. Registration does not test this permission.

If no status appears, search the `render-pr` Lambda log for `commit status not posted`. The line
gives the cause and the run ID. After a missing permission, a rate limit or an outage, that run posts
no more statuses. Its comments and its result are not affected. An older status of the same commit then stays, so
read the comment and plan again.

### Require it before a merge

A branch protection rule or ruleset can require a status by its exact name, for example
`openci-tf/plan: infra/network`. openci-tf never changes these rules.

- A required status blocks **every** pull request until that folder is planned on its latest commit.
  [Automatic plans](GITHUB_WEBHOOK.md#automatic-plans) cover only the folders that changed. Require a folder only if
  each pull request plans it.
- Do not require a `destroy-plan` status. Most pull requests never ask for one.
- Test that statuses appear before you require one. Without the permission, the rule would block every merge.
- Copy the exact name from the merge box. GitHub ignores upper and lower case in status names, so some folders
  have a fixed code of 16 characters behind the path, as in `openci-tf/plan: infra/Network [1a2b3c4d5e6f7a8b]`.
  The code keeps a pass of `infra/network` from hiding a failure of `infra/Network`. A path gets a code if it
  contains a capital letter, a character outside ASCII or two spaces in a row. A path ending in a space
  followed by one or more hexadecimal digits in brackets also gets a code, even for `infra/a [a]`.
- The code depends on the path alone. It never changes between plans, but a renamed folder gets a new name.
- After upgrading from a preview build, check **every required plan status**, including names that
  previously had no code. Some names now have a code for the first time. Earlier codes grew from
  8 to 16 characters. Plan each affected folder once and compare the name in the merge box with
  the branch rule. Replace any outdated names in the rule or GitHub will keep waiting and block merges.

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

   Both write `/openci-tf/clone-token/ORG-REPO-control` and replace what is there. If this
   repository is registered already, follow [Rotation](#rotation) instead. If only another
   repository's registration uses that name, [store the PAT](#store-a-replacement-pat)
   under a new name and pass that name as `--github-token-ssm` in step 3.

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
limited to Metadata read, Contents read, Issues write and Pull requests write. Plans
request one more token that can only write [commit statuses](#plan-results-next-to-the-merge-button). The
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
   | Commit statuses | Read and write (optional) | Plan results [next to the merge button](#plan-results-next-to-the-merge-button). |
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
   downloaded key file afterwards. If this repository is registered already, follow
   [Rotation](#rotation) instead of steps 3 and 4. If only another repository's
   registration uses that name, first
   [give that one its own name](#store-a-replacement-pat).
4. Register the repository with the same `just register-repo` command as above. An App
   is not a collaborator, so `--github-capability-collaborator` is required. Then run
   `just create-webhook` with the same `--github-token-ssm` path.

Store one credential per repository, even when the App is installed on several. Each
names its repository, and registration refuses one that names another.

To switch a registered repository from a PAT to an App, do steps 1 and 2, then follow
[Rotation](#rotation). To replace the App's key, generate a new one and follow the same
section. To switch back, follow it with a new PAT. An existing webhook stays valid, so skip
`just create-webhook`. Comments that the PAT's owner posted stay as they are, because
openci-tf only replaces comments of its own login. A pipeline that is part way through
continues in a new comment. A confirmation prompt that was open at the switch still works
and stays on the pull request afterwards.

Deploy this release before you store an App credential. An older Lambda image would send
the stored text to GitHub as if it were a token. [Private module access](PRIVATE_MODULE_AUTH.md)
is separate and does not use the App.

## Rotation

The controller reads the GitHub credential from the parameter named in each registration.
The install commands always write the default name,
`/openci-tf/clone-token/ORG-REPO-control`. A registration can use another name, and
several can share one. Keep the old credential valid until step 5.

Do not run `just register-repo` again to rotate. It rewrites the whole registration and
keeps only the review requirement and the automatic plan setting. A custom webhook secret
name, download URLs or Infracost key are lost unless you pass them again.

Deploy this release first. Use hub credentials and run the commands from the repository
root. With a custom project name, export `OPENCI_TF_PROJECT` too. On a config0 add-on,
read [the add-on differences](#rotate-on-a-config0-add-on) first.

1. List the name that each registration uses.

   ```sh
   export AWS_REGION=<install-region> AWS_DEFAULT_REGION=<install-region>
   fingerprint() {
     local value; value="$(cat)"
     case "$value" in '{'*) value="$(printf '%s' "$value" | jq -r .private_key)" ;; esac
     if [ -z "$value" ]; then echo unreadable; return; fi
     printf '%s' "$value" | openssl dgst -sha256 -r | cut -c1-12
   }
   list_credentials() {
     aws dynamodb query --region "$AWS_REGION" --table-name <project>-settings \
       --key-condition-expression 'pk = :pk' \
       --expression-attribute-values '{":pk":{"S":"repo"}}' --output json |
       jq -r '.Items[] | [.ssm_openci_tf_github_token.S // "none", .repo_name.S, .sk.S] | @tsv' |
       while read -r name repo trigger; do
         printf '%s  %s  %s  %s\n' "$(aws ssm get-parameter --region "$AWS_REGION" \
           --name "$name" --with-decryption --query Parameter.Value --output text |
           fingerprint)" "$name" "$repo" "$trigger"
       done
   }
   list_credentials
   ```

   Each line shows a fingerprint, the parameter name, the repository and the trigger ID.
   Lines with the same fingerprint hold the same PAT or App key, even under different
   names. Replace all of them before you revoke it. If the account and Region have another
   install, list its `<project>-settings` table too.
2. Store the replacement. Use one of these for each name or repository.
   - [A PAT](#store-a-replacement-pat)
   - [A GitHub App credential](#store-a-replacement-app-credential)
3. Run `list_credentials` again. Every line you are replacing must show the new
   fingerprint, and the other lines must be unchanged. The new fingerprint is
   `fingerprint <"$credential_file"` for a PAT and `fingerprint <./my-app.private-key.pem`
   for an App.
4. Comment `tf plan <folder>` on an open pull request of every affected repository. In the
   webhook's Recent Deliveries, the response for each affected trigger ID must be `200`
   with `"message": "Accepted"`, and the plan result must appear on the pull request. A
   `200` that says `Event ignored` proves nothing.
5. Wait until every run that started before you finished step 2 has ended. Then revoke the old PAT or
   delete the old App key in GitHub, and repeat step 4. Delete the local credential files.

### Store a replacement PAT

Create the PAT with the [permission table](#exact-minimum-fine-grained-repository-permissions)
above. If several repositories share the name, select all of them.

1. Put it in a private file. Paste it when `read` waits. It is not shown.

   ```sh
   credential_file="$(mktemp)"
   IFS= read -rs token && printf '%s' "$token" >"$credential_file"; unset token
   ```

2. Check it for every repository that uses the name. This only reads from GitHub.

   ```sh
   python3 -m src.platform.github.capability_verifier --token-stdin --repo ORG/REPO \
     --github-capability-pr-number <existing-pr> \
     --github-capability-collaborator <direct-collaborator> <"$credential_file"
   ```

3. Store it under the exact name from the list.

   ```sh
   aws ssm put-parameter --region "$AWS_REGION" --name '<registered-name>' \
     --type SecureString --key-id alias/<project>-foundation \
     --value "file://$credential_file" --overwrite
   ```

   This prints the new version. Version 1 means the name was mistyped and a new parameter
   was created. Delete that one and use the registered name.

If one PAT cannot cover every repository that shares a name, or two installs share it,
give a repository its own name. Run step 3 with a new `/openci-tf/clone-token/<name>` and
without `--overwrite`, so that it cannot replace another credential. Version 1 is right
here. `<name>` may hold letters, digits, `.`, `_` and `-`. Then
[change the registered name](#change-the-registered-name).

### Store a replacement App credential

An App credential works for one repository, and `just install-github-app` writes only that
repository's default name. Do this for each repository.

1. In the list, check who uses this default name. If another repository does, or a trigger
   of this one that must keep its PAT, first give that registration its own name with a
   PAT, as described above. `a-b/c` and `a/b-c` have the same default name, so only one of
   the two can use an App.
2. Run `just install-github-app` as in [the App setup](#use-your-own-github-app-instead),
   but keep the key file until the last step of the rotation.
   Registrations that already use the default name switch at once, so do step 3 right
   away.
3. Check the stored credential. This only reads from GitHub.

   ```sh
   aws ssm get-parameter --region "$AWS_REGION" --with-decryption \
     --name /openci-tf/clone-token/ORG-REPO-control --query Parameter.Value --output text |
     python3 -m src.platform.github.capability_verifier --token-stdin --repo ORG/REPO \
       --github-capability-pr-number <existing-pr> \
       --github-capability-collaborator <direct-collaborator>
   ```

4. For every trigger ID of this repository that is listed with another name,
   [change the registered name](#change-the-registered-name) to the default one.

### Change the registered name

This changes one field and keeps the rest of the registration. It fails if the trigger ID
does not use the old name. The webhook in GitHub stays as it is.

```sh
aws dynamodb update-item --region "$AWS_REGION" --table-name <project>-settings \
  --key '{"pk":{"S":"repo"},"sk":{"S":"<trigger-id>"}}' \
  --update-expression 'SET ssm_openci_tf_github_token = :new' \
  --condition-expression 'ssm_openci_tf_github_token = :old' \
  --expression-attribute-values '{":new":{"S":"<new-name>"},":old":{"S":"<old-name>"}}'
```

### Rotate on a config0 add-on

Use a PAT only, with the full permission table. The steps above are otherwise the same.
You do not need to run `just install --mode config0-addon` again after you store the PAT.

That install command, which also deploys a release, registers the default token name, the
configured `upstream_urls_json` and no Infracost key. If your registration uses other
values, run `install/register_repo.py` with them afterwards. Then make the list in step 1.

### Replace a standalone webhook secret

The controller reads the secret from the parameter named in each registration. That name
can differ from the default, and several registrations can share one. Deploy this release
first. Use hub credentials and the install's region.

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

   `just config` cannot write any other name with the foundation key. For another name
   under `/openci-tf/install/<project>/` or `/openci-tf/webhook/`, run:

   ```sh
   aws ssm put-parameter --region "$AWS_REGION" --name '<registered-name>' \
     --type SecureString --key-id alias/<project>-foundation \
     --value "file://$secret_file" --overwrite
   ```

   This prints the new version. Version 1 means the name was mistyped and a new parameter
   was created. Delete that one and use the registered name.

   The controller cannot decrypt a secret outside these two paths. Store such a secret
   under a new `/openci-tf/webhook/<name>` without `--overwrite`. Version 1 is right here.
   Then change the name in
   each registration with [this command](#change-the-registered-name), using
   `webhook_secret_ssm` in place of `ssm_openci_tf_github_token`.
4. In GitHub, set the value from the file as the secret of every webhook whose registration
   uses this name. Then run `rm -f "$secret_file"`.
5. Send a new event to each webhook, for example by commenting `tf plan <folder>` on a pull
   request. Its response under Recent Deliveries must be `200` with
   `"message": "Accepted"`.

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
   - **PAT or App key:** follow [Rotation](#rotation) to its last step, which revokes the
     old one.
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
