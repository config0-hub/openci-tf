// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
export type RunState = "complete" | "in-progress" | "failed" | "drift" | "unknown" | "skipped";
export type SafeRunAction = "plan" | "drift" | "report";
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
  action: SafeRunAction;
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
  // Absent means unavailable, empty means none. Masked addresses can repeat.
  resource_changes?: Array<{ address: string; action: string }>;
  resource_changes_truncated?: boolean;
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

export interface RunsResponse {
  runs: RunRecord[];
  cursor?: string;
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
