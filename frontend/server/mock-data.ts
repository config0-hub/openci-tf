// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
const HOUR = 3_600;
const DAY = 86_400;
const now = Math.floor(Date.now() / 1_000);
const sha = "4e8a4fb977e7fdf2bc891a1e21470c52aa44b634";
const digest = "71f75b8166571193a881b99b1a6e71f9f459f551943492e225c584fdc550dc8";

export const mockRepos = [
  { repo_name: "acme/payments-infra", trigger_ids: ["payments-prod", "payments-staging"], require_approval: true },
  { repo_name: "acme/network-foundation", trigger_ids: ["network-prod"], require_approval: false },
  { repo_name: "acme/edge-routing", trigger_ids: ["edge-prod"], require_approval: true },
];
export const emptyMockRepos: typeof mockRepos = [];

export const mockAccounts = [
  {
    alias: "hub-production",
    account_id: "123456789012",
    role_name: "openci-tf-executor-local",
  },
  {
    alias: "network-production",
    account_id: "210987654321",
    role_name: "openci-tf-executor-remote",
  },
  {
    alias: "edge-production",
    account_id: "321098765432",
    role_name: "openci-tf-executor-edge",
  },
];
export const emptyMockAccounts: typeof mockAccounts = [];

export const mockLocks = [
  {
    repo_name: "acme/payments-infra",
    folder: "infra/database",
    holder_execution_id: "payments-prod-pr482-c9918.database.0",
    expires_at: now + 46 * 60,
  },
  {
    repo_name: "acme/network-foundation",
    folder: "infra/network",
    holder_execution_id: "network-prod-api07c2.network.0",
    expires_at: now + 2 * HOUR + 17 * 60,
  },
  {
    repo_name: "acme/expired-fixture",
    folder: "infra/old",
    holder_execution_id: "expired-lock-fixture",
    expires_at: now - 30,
  },
];
export const emptyMockLocks: typeof mockLocks = [];

export const mockGates = {
  enable_apply: true,
  folders_source: "latest-run-observation" as const,
  folders: [
    {
      repo_name: "acme/payments-infra",
      folder: "infra/api",
      trigger_id: "payments-prod",
      run_id: "run-complete",
      source_sha: sha,
      apply: true,
      destroy: false,
      observed_at: now - 7_420,
    },
    {
      repo_name: "acme/payments-infra",
      folder: "infra/database",
      trigger_id: "payments-prod",
      run_id: "run-failed",
      source_sha: sha,
      apply: true,
      destroy: true,
      observed_at: now - 14_200,
    },
    {
      repo_name: "acme/network-foundation",
      folder: "infra/network",
      trigger_id: "network-prod",
      run_id: "run-complete",
      source_sha: sha,
      apply: false,
      destroy: false,
      observed_at: now - 7_420,
    },
  ],
};
export const emptyMockGates: typeof mockGates = {
  enable_apply: false,
  folders_source: "latest-run-observation",
  folders: [],
};

export const mockRuns = [
  {
    run_id: "run-progress",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "plan",
    status: "running",
    folder_count: 3,
    created_at: now - 420,
    updated_at: now - 70,
    expire_ttl: now + 89 * DAY,
  },
  {
    run_id: "run-complete",
    trigger_id: "payments-prod",
    repo_name: "acme/network-foundation",
    commit_hash: sha,
    action: "report",
    status: "succeeded",
    folder_count: 2,
    created_at: now - 7_420,
    updated_at: now - 6_900,
    expire_ttl: now + 88 * DAY,
  },
  {
    run_id: "run-failed",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "plan",
    status: "failed",
    folder_count: 2,
    created_at: now - 14_200,
    updated_at: now - 13_780,
    expire_ttl: now + 87 * DAY,
  },
  {
    run_id: "run-apply",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "apply",
    status: "succeeded",
    phase: "confirmation",
    requested_by: "sample-requester",
    confirmed_by: "sample-confirmer",
    notification_target: { type: "github_pr", pr_number: 482 },
    created_at: now - 16_000,
    updated_at: now - 15_700,
    expire_ttl: now + 87 * DAY,
  },
  {
    run_id: "run-apply-request",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "apply",
    status: "succeeded",
    phase: "request",
    requested_by: "sample-requester",
    notification_target: { type: "github_pr", pr_number: 482 },
    created_at: now - 16_400,
    updated_at: now - 16_380,
    expire_ttl: now + 87 * DAY,
  },
  {
    run_id: "run-destroy",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "destroy",
    status: "failed",
    phase: "confirmation",
    requested_by: "sample-requester",
    confirmed_by: "sample-confirmer",
    notification_target: { type: "github_pr", pr_number: 482 },
    created_at: now - 20_000,
    updated_at: now - 19_500,
    expire_ttl: now + 87 * DAY,
  },
  {
    run_id: "run-drift",
    trigger_id: "payments-prod",
    repo_name: "acme/edge-routing",
    commit_hash: sha,
    action: "drift",
    status: "succeeded",
    drift_detected: true,
    folder_count: 1,
    created_at: now - DAY,
    updated_at: now - DAY + 330,
    expire_ttl: now + 86 * DAY,
  },
  {
    run_id: "run-drift-clean",
    trigger_id: "network-prod",
    repo_name: "acme/network-foundation",
    commit_hash: sha,
    action: "drift",
    status: "succeeded",
    drift_detected: false,
    folder_count: 1,
    created_at: now - DAY - 900,
    updated_at: now - DAY - 620,
    expire_ttl: now + 86 * DAY,
  },
  {
    run_id: "run-drift-unknown",
    trigger_id: "edge-prod",
    repo_name: "acme/edge-routing",
    commit_hash: sha,
    action: "drift",
    status: "succeeded",
    folder_count: 1,
    created_at: now - DAY - 1_800,
    updated_at: now - DAY - 1_510,
    expire_ttl: now + 86 * DAY,
  },
  {
    run_id: "run-expired-plan",
    trigger_id: "payments-prod",
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    action: "plan",
    status: "succeeded",
    folder_count: 1,
    created_at: now - 3 * DAY,
    updated_at: now - 3 * DAY + 410,
    expire_ttl: now + 84 * DAY,
  },
];

interface MockFolder {
  run_id: string;
  folder: string;
  folder_id: string;
  account_id: string;
  execution_id: string;
  attempt: number;
  status: string;
  drift_detected?: boolean;
  updated_at: number;
  expire_ttl: number;
  manifest_s3_uri?: string;
  manifest_sha256?: string;
  outcome?: { succeeded: boolean; error: string };
  plan_counts?: { add: number; change: number; destroy: number };
  resource_changes?: Array<{ address: string; action: string }>;
  resource_changes_truncated?: boolean;
  failure_details?: { stage: string; summary?: string; detail?: string; file?: string; line?: number; error_count?: number };
  apply_result?: {
    totals?: { add: number; change: number; destroy: number };
    completed?: { create: number; update: number; delete: number };
    operations?: Array<{ address: string; action: string; status: string }>;
  };
  unmerged_apply?: {
    pr_number: number;
    applied_at: number;
    checked_at: number;
    pr_state: "open" | "closed" | "unknown";
    title?: string;
    author?: string;
  };
}

const folder = (run_id: string, path: string, status: string, offset: number, manifest = true): MockFolder => ({
  run_id,
  folder: path,
  folder_id: Buffer.from(path).toString("base64url"),
  account_id: path.includes("network") ? "210987654321" : "123456789012",
  execution_id: `${run_id}.${offset}.0`,
  attempt: 0,
  status,
  updated_at: now + offset,
  expire_ttl: now + 84 * DAY,
  ...(manifest ? {
    manifest_s3_uri: `s3://openci-tf-tmp-123456789012/openci-tf/acme/${run_id}/${path}/manifest.json`,
    manifest_sha256: digest,
  } : {}),
});

const networkChanges = [
  { address: "data.aws_ami.base", action: "read" },
  {
    address: 'module.network["production-ap-northeast-1"].module.private_subnets.aws_route_table_association.internal["subnet-0a1b2c3d4e5f60718"]',
    action: "create",
    fields: [{ path: "id", change: "add", unknown_after_apply: true }],
  },
  {
    address: "aws_instance.gateway",
    action: "update",
    fields: [
      { path: "instance_type", change: "update", before: '"t3.nano"', after: '"t3.micro"' },
      { path: "user_data", change: "update", sensitive: true },
      { path: "metadata", change: "update", multiline: true },
    ],
  },
  {
    address: "aws_subnet.private",
    action: "replace",
    replace_order: "delete_then_create",
    fields: [
      { path: "cidr_block", change: "update", before: '"10.0.1.0/24"', after: '"10.0.2.0/24"', forces_replacement: true },
      { path: "id", change: "update", before: '"subnet-0a1b2c3d4e5f60718"', unknown_after_apply: true },
    ],
    fields_omitted: 2,
  },
  {
    address: 'aws_route.legacy["old"]',
    action: "delete",
    reason: 'because key ["old"] is not in for_each map',
    fields: [{ path: "destination_cidr_block", change: "remove", before: '"10.9.0.0/16"' }],
  },
];

const networkText = [
  "Terraform will perform the following actions:",
  "",
  '  # aws_route.legacy["old"] will be destroyed',
  '  # (because key ["old"] is not in for_each map)',
  '  - resource "aws_route" "legacy" {',
  '      - destination_cidr_block = "10.9.0.0/16" -> null',
  "    }",
  "",
  "  # aws_subnet.private must be replaced",
  '-/+ resource "aws_subnet" "private" {',
  '      ~ cidr_block = "10.0.1.0/24" -> "10.0.2.0/24" # forces replacement',
  '      ~ id         = "subnet-0a1b2c3d4e5f60718" -> (known after apply)',
  "    }",
  "",
  "  # aws_instance.gateway will be updated in-place",
  '  ~ resource "aws_instance" "gateway" {',
  '      ~ instance_type = "t3.nano" -> "t3.micro"',
  "      ~ user_data     = (hidden)",
  "    }",
].join("\n");

// Shaped like GET .../artifacts?view=plan. A second page starts at next_line.
export const mockPlans: Record<string, Array<Record<string, unknown>>> = {
  "run-complete/infra/network": [
    {
      view: "plan", artifact: "tf/plan.out", text: networkText, first_line: 1, next_line: 20,
      plan_counts: { add: 2, change: 1, destroy: 2 }, changes: networkChanges,
    },
    {
      view: "plan", artifact: "tf/plan.out", first_line: 20,
      text: '\n  # data.aws_ami.base will be read during apply\n <= data "aws_ami" "base" {\n    }\n\nPlan: 2 to add, 1 to change, 2 to destroy.',
    },
  ],
  "run-complete/infra/dns": [{
    view: "plan", artifact: "tf/plan.out", first_line: 1, plan_counts: { add: 0, change: 0, destroy: 0 }, changes: [],
    text: "No changes. Your infrastructure matches the configuration.",
  }],
  "run-drift/infra/edge": [{
    view: "plan", artifact: "tf/plan.out", first_line: 1, plan_counts: { add: 0, change: 1, destroy: 0 },
    text: '  # aws_security_group.edge will be updated in-place\n  ~ resource "aws_security_group" "edge" {\n      ~ description = "edited by hand" -> "edge"\n    }\n\nPlan: 0 to add, 1 to change, 0 to destroy.',
    changes: [{
      address: "aws_security_group.edge", action: "update",
      fields: [{ path: "description", change: "update", before: '"edited by hand"', after: '"edge"' }],
    }],
  }],
};

export const mockFolders: Record<string, ReturnType<typeof folder>[]> = {
  "run-progress": [folder("run-progress", "infra/api", "running", -70, false)],
  "run-complete": [
    {
      ...folder("run-complete", "infra/network", "succeeded", -6_960),
      plan_counts: { add: 2, change: 1, destroy: 2 },
      resource_changes: networkChanges.map(({ address, action }) => ({ address, action })),
      unmerged_apply: {
        pr_number: 471,
        applied_at: now - 2 * DAY,
        checked_at: now - 6_950,
        pr_state: "open",
        title: "Add a private subnet",
        author: "sample-author",
      },
    },
    { ...folder("run-complete", "infra/dns", "succeeded", -6_900), plan_counts: { add: 0, change: 0, destroy: 0 }, resource_changes: [] },
  ],
  "run-failed": [
    folder("run-failed", "infra/api", "succeeded", -13_850),
    { ...folder("run-failed", "infra/database", "failed", -13_780), outcome: { succeeded: false, error: "terraform validate exited 1: unsupported argument at database/main.tf:42" }, failure_details: { stage: "validate", summary: "Unsupported argument", detail: "An argument named \"size\" is not expected here.", file: "main.tf", line: 42, error_count: 2 } },
  ],
  "run-apply-request": [],
  "run-apply": [
    {
      ...folder("run-apply", "infra/api", "succeeded", -15_700, false),
      apply_result: {
        totals: { add: 1, change: 1, destroy: 0 },
        completed: { create: 1, update: 1, delete: 0 },
        operations: [
          { address: "aws_sqs_queue.jobs", action: "create", status: "completed" },
          { address: "aws_lambda_function.worker", action: "update", status: "completed" },
        ],
      },
    },
  ],
  "run-destroy": [
    {
      ...folder("run-destroy", "infra/database", "failed", -19_500, false),
      outcome: { succeeded: false, error: "step failed with exit code 1" },
      failure_details: { stage: "destroy", summary: "deleting DB instance: still in use", file: "main.tf", line: 12, error_count: 1 },
      apply_result: {
        completed: { create: 0, update: 0, delete: 1 },
        operations: [
          { address: "aws_db_instance.main", action: "delete", status: "failed" },
          { address: "aws_security_group.db", action: "delete", status: "completed" },
        ],
      },
    },
  ],
  "run-drift": [
    { ...folder("run-drift", "infra/edge", "succeeded", -DAY + 330), drift_detected: true, plan_counts: { add: 0, change: 1, destroy: 0 }, resource_changes: [{ address: "aws_security_group.edge", action: "update" }] },
  ],
  "run-drift-clean": [
    { ...folder("run-drift-clean", "infra/network", "succeeded", -DAY - 620), drift_detected: false },
  ],
  "run-drift-unknown": [folder("run-drift-unknown", "infra/edge", "succeeded", -DAY - 1_510)],
  "run-expired-plan": [folder("run-expired-plan", "infra/api", "succeeded", -3 * DAY + 410)],
};

const entry = (name: string, run: string, path: string, expires: number, size = 1_248) => ({
  name,
  s3_uri: `s3://openci-tf-tmp-123456789012/openci-tf/acme/${run}/${path}/${name}`,
  content_type: name.endsWith(".json") ? "application/json" : "text/plain",
  size,
  checksum: digest,
  expires_at: new Date(expires * 1_000).toISOString().replace(".000Z", "Z"),
});

function manifest(run: string, path: string, action: string, expires: number, failure_reason?: string) {
  const entries = [
    entry("init.out", run, path, expires, 928),
    entry("validate.out", run, path, expires, 314),
    entry("tf/plan.out", run, path, expires, 5_842),
    entry("drift.json", run, path, expires, 64),
  ];
  if (failure_reason) entries.length = 2;
  if (action !== "drift" && !failure_reason) {
    entries.push({ ...entry("plan.tfplan", run, path, expires, 8_413_120), content_type: "application/octet-stream" });
    entries.push(entry("tfsec.json", run, path, expires, 2_048));
    entries.push(entry("infracost.json", run, path, expires, 1_416));
  }
  return {
    version: 1,
    run_id: run,
    repo_name: "acme/payments-infra",
    commit_hash: sha,
    account_id: "123456789012",
    folder: path,
    action,
    attempt: 0,
    execution_id: `${run}.0.0`,
    generated_at: new Date((mockRuns.find((item) => item.run_id === run)?.updated_at ?? now - HOUR) * 1_000).toISOString().replace(".000Z", "Z"),
    manifest_s3_uri: `s3://openci-tf-tmp-123456789012/openci-tf/acme/${run}/${path}/manifest.json`,
    manifest_sha256: digest,
    entries,
    ...(failure_reason ? { failure_reason } : {}),
  };
}

export const mockManifests: Record<string, ReturnType<typeof manifest>> = {
  "run-complete/infra/network": manifest("run-complete", "infra/network", "report", now + DAY),
  "run-complete/infra/dns": manifest("run-complete", "infra/dns", "report", now + DAY),
  "run-failed/infra/api": manifest("run-failed", "infra/api", "plan", now + DAY),
  "run-failed/infra/database": manifest("run-failed", "infra/database", "plan", now + DAY, "terraform validate exited 1: unsupported argument at database/main.tf:42"),
  "run-drift/infra/edge": manifest("run-drift", "infra/edge", "drift", now + DAY),
  "run-drift-clean/infra/network": manifest("run-drift-clean", "infra/network", "drift", now + DAY),
  "run-drift-unknown/infra/edge": manifest("run-drift-unknown", "infra/edge", "drift", now + DAY),
  "run-expired-plan/infra/api": manifest("run-expired-plan", "infra/api", "plan", now - 2 * DAY),
};
