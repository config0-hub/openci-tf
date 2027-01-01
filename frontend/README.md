# openci-tf console

The console is a Vite/React app plus a small Hono Node server. The server serves
the static login shell and assets publicly, protects every `/api/*` request with
the shared console bearer token, SigV4-signs those requests for API Gateway,
serves `dist/`, and exports `handler` from `server-dist/lambda.js` for
`hono/aws-lambda`.

## Run from the repository root

Use Node 22, npm and just. From the checkout root, load your existing
short-lived AWS credentials into the environment (`AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` for temporary credentials).
Use the region of your installed core API. Copy the installed `api_url` output
verbatim into `OPENCI_TF_API_BASE`. The default stage has no path suffix.
The signing role needs an entry in the [API caller policy](../docs/API.md#caller-policy).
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
   The Drift badge in the wide sidebar counts drifted targets in the loaded
   checks. A plus sign means older pages may hold more. Phones show the same
   count on the Drifted filter.
3. Open a run and compare its pinned SHA, folders and manifest with the API.
   Outcome, target and risk come first. Each folder then has Changes, Plan text
   and Files. Changes puts deletions and replacements first and can be searched.
   Open a change to read its fields, or Plan text for the checked plan output.
   View output reads a text or JSON artifact on demand when authorized.
   Plan binaries stay in storage. Apply and destroy are requested, confirmed
   and run from GitHub only.
   Choose Apply and destroy to see what was recorded for them. A request and
   the confirmed run are separate entries. The filter appears when the API role
   has the `mutation_history` read class.
4. Use the phone menu to check the admin pages if the role has admin reads.
   New run supports plan, drift and report only. Reviewing the console
   requires no submission.

For a local check without AWS, run
`CONSOLE_MOCK_API=1 CONSOLE_TOKEN=local-console-token just console-local`
and sign in with `local-console-token`. Only the local development server
can serve these fixtures. The [offline design](../docs/console-preview/README.md)
is a separate simulation. The production console uses
the authenticated API and ships no preview data.

## Production build and checks

```bash
cd frontend
npm run typecheck
npm test
npm run build
```

Create the Lambda deployment artifact with:

```bash
cd frontend
npm run package:lambda
```

The packaging script runs the production build, installs only locked runtime
npm dependencies into an isolated staging directory, and writes
`frontend/build/openci-tf-console.zip`. The zip has `server-dist/`, `dist/`,
`node_modules/`, and `package.json` at its root; Terraform uses
`server-dist/lambda.handler` and serves static assets from `/var/task/dist`.
Generated staging files and the zip are gitignored.

Run the built Hono app locally with `npm start`. `CONSOLE_STATIC_ROOT` may point
to a different built-asset directory; it defaults to `frontend/dist` when run
from this directory. `CONSOLE_TOKEN` is the local-development override. In the
Lambda deployment, only `CONSOLE_TOKEN_PARAMETER` is set; the server fetches and
decrypts that exact SSM SecureString once at cold start. The Hono server serves
static files without auth and enforces `Authorization: Bearer <token>` on every
`/api/*` request.

## Data and assets

Runs reads authorized `GET /runs` pages newest first and requests the folder
summaries for those runs with bounded concurrency. Ten rows make a display
page. The plus sign in the rail means older API pages remain. The registry
order determines recency before display filters or sorting. Runs without a
resolved folder show their trigger and remain available by run ID. Other runs
show the pipeline name or the first folder and how many more ran. The pipeline
view uses the same records.

Plan and report totals add up `plan_counts` from the folder records. A partial
total says how many folders it covers. A missing count is unknown, never zero.
A replacement counts as one add and one destroy. `resource_changes` lists what
a plan, report or drift check would change. An absent list means unavailable, an
empty one means none. A cut list says so and keeps the plan's destroy count
beside it. The console reads no plan for these.

Opening a change or Plan text sends one `view=plan` request for that folder. The
API checks the stored text against its manifest and hides secret-looking values
before it answers. Both panes share the answer, and longer plans load page by
page. The console shows only the field values the API sends and never works them
out from the text. Denied, missing and expired plans each get their own message.
When an open plan expires, or the API refuses a later page as denied, missing or
expired, every loaded page leaves both panes and only the recorded summary stays.
A network or service failure keeps the loaded pages and offers a retry.
The binary plan is never read.

Risk adds up the recorded destroy counts. It follows the pull request comment and
shows deletions and replacements separately, such as `1 to delete, 1 to replace`,
only when every folder's list of changes is complete. Otherwise it gives the destroy
total. It says when a folder has no totals and never calls that safe. `failure_details` names the failed stage and place. Its
error text is absent when the caller cannot read plan text, and the page says so.
`requested_by` and `confirmed_by` appear only when recorded.

In Changes, a field that did not exist before shows Not set. Sensitive values, values
known only after the apply, and values the plan text does not give in full each keep
their own wording.

Apply and destroy history is read-only. It needs the `mutation_history` read class
described in [the API guide](../docs/API.md#apply-and-destroy-history). Without it the
Runs page says that these runs are not listed. A request never reads as a finished
apply. A missing result reads as unknown, never as zero changes. The API serves no
files or plan text for these runs, and refuses destroy previews to every caller.

When another, unmerged pull request last applied to a folder's state, the run
page shows the `unmerged_apply` snapshot stored with that folder. The console
never asks GitHub, so it does not follow a later merge.

Execution and drift findings are separate. Only a successful drift execution
and an explicit boolean from the applicable run or folder establish its result.
When one folder fails or is locked, the run has no overall result, but each
folder that succeeded keeps its own.
A missing folder result never inherits a clean run result. Needs attention
drops an old drift or unknown result once newer checks cover every folder
behind it. The old run keeps its evidence, marked Historical or Newer
check exists. Failed runs stay counted. FILED refers to a
manifest entry, independently of whether the step succeeded. A gate
observation describes the last observed pinned config for one folder.

The owl, Terraform mark, Lucide icons, Inter and JetBrains Mono fonts and
styles come from [the approved console design](../docs/console-preview/DESIGN.md).
Font and icon licenses ship under `public/fonts/`. The Terraform mark comes
from SVG Logos via Iconify (CC0). Trademarks belong to their owners.
