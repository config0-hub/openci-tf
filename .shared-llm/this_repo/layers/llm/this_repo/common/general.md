# openci-tf

openci-tf runs Terraform and OpenTofu checks on GitHub pull requests.
The header's `just update` refers to llm-config-setup only. Here it deploys.
[Regenerate these files locally](.shared-llm/this_repo/README.md).

Start in `src/domain/` for command rules and `src/services/` for Lambda handlers.
Use `openci-tf-pipeline` with [Pipelines](docs/PIPELINES.md) to trace a run.
Plan and drift are read-only. [Apply and destroy](docs/APPLY.md) need a pinned plan and confirmation.

Run `just test` with Docker and an aws-execution-engine checkout at
`../aws-execution-engine` or set `ENGINE_REPO_PATH`. The build downloads tools.
Rerun that snapshot offline with `docker run --rm --network none openci-tf-test`.

Get explicit approval for live or cloud actions. Keep apply, destroy and remote Git
changes in the user's own session. Push or change PRs only if the user owns the remote and explicitly approves.
