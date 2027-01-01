// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
export type RunState = "complete" | "in-progress" | "failed" | "drift" | "unknown" | "skipped";
export type SafeRunAction = "plan" | "drift" | "report";
// The console starts read-only runs. A record can describe the others.
export type RunAction = SafeRunAction | "plan_destroy" | "apply" | "destroy";
export type FolderMode = "all" | "explicit";

export interface CreateRunRequest {
  trigger_id: string;
  commit_hash: string;
  action: SafeRunAction;
  folder_mode: FolderMode;
  folders: string[];
  idempotency_key: string;
  notification_target: { type: "registry" };
}

export interface CreateRunResponse {
  run_id: string;
}

export interface RunRecord {
  notification_target?: { type: string; pr_number?: number };
  pipeline?: string;
  pipeline_step?: number;
  step_count?: number;
  run_id: string;
  trigger_id: string;
  repo_name: string;
  commit_hash: string;
  action: RunAction;
  // Only on apply and destroy. A request asked for a confirmation and changed nothing. Absent means not known.
  phase?: "request" | "confirmation";
  // GitHub logins, absent when not recorded. Never fall back to a pull request author.
  requested_by?: string;
  confirmed_by?: string;
  request_source?: "comment" | "pull_request";
  // Why the run stopped before any folder started.
  failure?: { stage: string; summary: string };
  status: string;
  drift_detected?: boolean;
  folder_count?: number;
  created_at: number;
  updated_at: number;
  expire_ttl: number;
}

export interface PlanCounts {
  add: number;
  change: number;
  destroy: number;
}

// Masked addresses can repeat.
export interface ResourceChange {
  address: string;
  action: string;
}

// One error of the stage that failed. Callers who cannot read plan text get no summary, detail or address.
export interface FailureDetails {
  stage: string;
  summary?: string;
  detail?: string;
  address?: string;
  file?: string;
  line?: number;
  error_count?: number;
}

// What an apply or destroy printed while it ran, which can differ from its plan.
export interface ApplyResult {
  totals?: PlanCounts;
  completed?: { create: number; update: number; delete: number };
  // Absent when the caller cannot read resource names.
  operations?: Array<ResourceChange & { status: string }>;
  operations_truncated?: boolean;
}

// Another pull request that last applied to this folder's state, as checked when this run
// finished. "unknown" means GitHub did not say whether it merged.
export interface UnmergedApply {
  pr_number: number;
  applied_at: number;
  checked_at: number;
  pr_state: "open" | "closed" | "unknown";
  title?: string;
  author?: string;
}

export interface FolderRecord {
  unmerged_apply?: UnmergedApply;
  // Absent means unknown. A replacement counts in both add and destroy.
  plan_counts?: PlanCounts;
  // Absent means unavailable, empty means none.
  resource_changes?: ResourceChange[];
  resource_changes_truncated?: boolean;
  failure_details?: FailureDetails;
  apply_result?: ApplyResult;
  checks?: Array<{ kind: string; status: string; name?: string; message?: string; resource?: string }>;
  step_index?: number;
  run_id?: string;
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
  outcome?: {
    succeeded?: boolean;
    error?: string;
    reply?: string;
  };
}

export interface ArtifactEntry {
  name: string;
  s3_uri: string;
  content_type: string;
  size: number;
  checksum: string;
  expires_at: string;
}

export interface Manifest {
  execution_id: string;
  action: string;
  generated_at: string;
  manifest_s3_uri: string;
  manifest_sha256: string;
  entries: ArtifactEntry[];
  failure_reason?: string;
}

export interface FieldChange {
  path: string;
  change: string;
  // Literals as the plan printed them. Absent when sensitive, unknown or multiline.
  before?: string;
  after?: string;
  sensitive?: boolean;
  unknown_after_apply?: boolean;
  multiline?: boolean;
  forces_replacement?: boolean;
}

export interface ChangeDetails extends ResourceChange {
  replace_order?: string;
  reason?: string;
  fields?: FieldChange[];
  fields_omitted?: number;
}

// One page of a folder's checked plan text. Only the first page has changes.
export interface PlanPage {
  text: string;
  expires_at?: string;
  next_line?: number;
  plan_counts?: PlanCounts;
  changes?: ChangeDetails[];
  changes_omitted?: number;
}

export interface RunsResponse {
  runs: RunRecord[];
  cursor?: string;
  // Present only when the list includes apply and destroy runs.
  mutation_history?: true;
}

export interface RunRegistryDetailData {
  run: RunRecord;
  folders: FolderRecord[];
  clockOffsetMs?: number;
}

export function runState(run: Pick<RunRecord, "status" | "drift_detected">): RunState {
  const status = run.status.toLocaleLowerCase();
  if (["failed", "infrastructure_error"].includes(status)) return "failed";
  if (["accepted", "running", "in_progress"].includes(status)) return "in-progress";
  if (status === "skipped") return "skipped";
  if (status !== "succeeded") return "unknown";
  return run.drift_detected === true ? "drift" : "complete";
}

export function driftResultNote(run: Pick<RunRecord, "action" | "status" | "drift_detected">): string | undefined {
  if (run.action !== "drift" || run.status !== "succeeded") return undefined;
  if (run.drift_detected === false) return "DRIFT RESULT · CLEAN";
  if (typeof run.drift_detected !== "boolean") return "DRIFT RESULT UNKNOWN · NO AUTHORITATIVE RESULT FILED";
  return undefined;
}

export const stateWords: Record<RunState, string> = {
  complete: "COMPLETE",
  unknown: "UNKNOWN",
  skipped: "SKIPPED",
  "in-progress": "IN PROG",
  failed: "FAILED",
  drift: "DRIFT",
};

export const stateMarks: Record<RunState, string> = {
  complete: "✓",
  unknown: "?",
  skipped: "–",
  "in-progress": "▸",
  failed: "×",
  drift: "⚑",
};
