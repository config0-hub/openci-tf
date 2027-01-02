# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

openci-tf is an AWS-backed GitHub pull request automation service. Operators use
`just`, the AWS CLI, and IAM-authenticated HTTP routes documented in
[docs/API.md](docs/API.md). End users interact through GitHub pull request
comments and the AWS Management Console links embedded in those comments.

## Users

Primary users are platform and DevOps engineers who install and operate
openci-tf across repositories and AWS accounts. They monitor run health,
investigate failures, and manage installation-level configuration. Application
team developers interact with openci-tf mainly through GitHub PR comments, which
are the primary user interface for pull request results.

## Product Purpose

openci-tf checks Terraform and OpenTofu changes in GitHub pull requests.
Apply and destroy are disabled by default.

GitHub PR comments are the primary result view. They summarize folder status,
drift, security findings, and cost, with detailed output kept behind collapsed
sections. Plan, drift, destroy-plan, apply, and destroy terminal comments share
one visual system: a folder summary line, blockquoted Setup/Plan/Security/Cost/
Execution/Artifacts children for read-only work, and collapsed Metadata at the
bottom of non-report comments.

## Positioning

The service is designed as a safe path for infrastructure review in pull
requests. It keeps the high-risk mutation path separate from read-only plan work,
pins every run to the PR head SHA, records bounded artifacts, and exposes enough
operator state to troubleshoot installations without reaching directly into AWS
resources first.

## Operating Context

- Backing API: AWS IAM-authenticated HTTP routes on API Gateway
  ([docs/API.md](docs/API.md)).
- Run artifacts live in S3 under `openci-tf-tmp-<account-id>` with bounded
  retention; run registry rows use a 90-day default DynamoDB TTL.
- Core concepts: runs, folder executions, manifests, artifacts, locks,
  registered repos/accounts/targets, and apply/destroy gates.
- Opening a PR or pushing to it plans the changed folders when the repository
  setting is on.
- PR comments support `tf plan`, `tf drift pipeline <name>` and `tf report`.
  `tf apply` and `tf destroy` require [confirmation](docs/APPLY.md).

## Capabilities and Constraints

- Programmatic and operator access through AWS IAM on the documented core API.
- Run observability across authorized trigger partitions with server-side filters
  and cursor pagination when callers are granted the matching routes.
- Operator visibility for registered repositories, accounts, locks, and mutation
  gates through the admin read routes when a caller policy includes them.
- For `tf report`, any successfully parsed nonzero Terraform/OpenTofu plan delta
  is presented as drift. Zero changes are clean. Missing or invalid evidence
  remains unknown, and execution failure still takes precedence.
- `tf report` comments keep every non-clean folder visible, ordered by the worst
  execution, security, or drift condition. Clean folders are collapsed.
- One expansion of a `tf report` folder comment shows the human-readable plan
  output inline. Low-frequency setup, cost, security detail, and download
  pointers can stay collapsed.
- Managed PR comment identity and replacement semantics remain stable so repeated
  runs update the intended folder and report summary comments.
- PR comment status indicators pair an icon with a text label so meaning does not
  depend on color alone.
- Apply and destroy must not bypass the two-step confirmation flow in
  [docs/APPLY.md](docs/APPLY.md).

## Product Principles

- Keep read-only plan work and mutation work structurally isolated.
- Make failure details actionable without exposing secrets or unbounded output.
- Make drift and security findings scannable in GitHub PR comments before showing
  detailed artifacts.
- Treat retention as real: views should show when artifacts are bounded or
  expired instead of implying permanence.
- Keep automation surfaces thin over the documented core API and GitHub comments.