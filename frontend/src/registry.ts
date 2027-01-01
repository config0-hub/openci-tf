// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { createContext, useContext } from "react";
import { useInfiniteQuery, useQueries } from "@tanstack/react-query";
import { listFolders, listRuns, serverNow } from "./api";
import { runState, type FolderRecord, type PlanCounts, type RunRecord } from "./types";
import { validateCursorSearch, type CursorSearch } from "./Pagination";

export interface RunsSearch extends CursorSearch {
  trigger_id?: string;
  repo?: string;
  view?: "drift";
  layout?: "list";
  q?: string;
  group?: string;
  repository?: string;
  order?: string;
  action?: string;
  execution?: string;
  page?: number;
}
export function validateRuns(search: Record<string, unknown>): RunsSearch {
  const result: RunsSearch = validateCursorSearch(search);
  for (const key of ["trigger_id", "repo", "q", "group", "repository", "order", "action", "execution"] as const) {
    if (typeof search[key] === "string") result[key] = search[key];
  }
  if (search.view === "drift") result.view = "drift";
  if (search.layout === "list") result.layout = "list";
  if (typeof search.page === "number" && Number.isSafeInteger(search.page) && search.page > 0)
    result.page = search.page;
  return result;
}

export function pullRequestUrl(repoName: string, number: number | undefined) {
  if (
    !number ||
    !Number.isSafeInteger(number) ||
    number < 1 ||
    !/^[a-z0-9-]+\/[a-z0-9_.-]+$/i.test(repoName) ||
    /\/\.{1,2}$/.test(repoName)
  )
    return;
  return `https://github.com/${repoName}/pull/${number}`;
}

export function pullRequest(run: RunRecord) {
  const target = run.notification_target;
  const number = target?.pr_number;
  const url = pullRequestUrl(run.repo_name, number);
  if (target?.type !== "github_pr" || !number || !url) return;
  return { number, url };
}

export function finding(run: RunRecord, folder?: FolderRecord) {
  if (run.action !== "drift") return;
  // A failed or locked folder ends the whole run that way. The other folders keep their own results.
  const ended = !["in-progress", "unknown"].includes(runState(run));
  if (folder ? !ended || folder.status !== "succeeded" : run.status !== "succeeded") return "Unknown";
  const value = folder ? folder.drift_detected : run.drift_detected;
  return value === true ? "Drifted" : value === false ? "Clean" : "Unknown";
}

export const execution = (run: Pick<RunRecord, "status">) =>
  (
    ({
      complete: "Completed",
      failed: "Failed",
      "in-progress": "In progress",
      unknown: "Unknown",
      skipped: "Skipped",
      drift: "Completed",
    }) as const
  )[runState(run)];

export function folderLocked(run: RunRecord, folder: FolderRecord) {
  // A skipped folder records the lock holder's status. Other folders may have run.
  return folder.status === "in_progress" &&
    (run.status === "skipped" || folder.execution_id === "skipped-" + folder.folder);
}

// The run URL scopes the fragment to a repository and trigger.
export function folderAnchor(folder: FolderRecord) {
  return `folder-${folder.account_id}-${folder.folder_id}`;
}

export interface Row {
  execution: ReturnType<typeof execution>;
  hash?: string;
  run: RunRecord;
  folders: FolderRecord[];
  target: string;
  key: string;
  result?: ReturnType<typeof finding>;
  historical?: boolean;
  rechecked?: boolean;
  recencyUnknown?: boolean;
  checks?: Row[];
}
export function targetKey(run: RunRecord, f: FolderRecord) {
  return JSON.stringify([run.trigger_id, run.repo_name, f.account_id, f.folder]);
}

function checkRow(run: RunRecord, folder: FolderRecord, historical: boolean): Row {
  return {
    run,
    key: targetKey(run, folder),
    target: folder.folder,
    folders: [folder],
    hash: folderAnchor(folder),
    execution: folderLocked(run, folder) ? "Skipped" : execution(folder),
    result: finding(run, folder),
    historical,
  };
}

export function isConfigFailure(folder: FolderRecord) {
  return folder.folder === "config" && folder.status === "infrastructure_error" && folder.account_id === "";
}

export function runTarget(run: RunRecord, folders: FolderRecord[]) {
  if (run.pipeline) return run.pipeline;
  if (!folders.length) return `Trigger ${run.trigger_id}`;
  const more = Math.max(folders.length, run.folder_count ?? 0) - 1;
  return folders[0].folder + (more ? ` + ${more} more` : "");
}

export const isPlan = (run: RunRecord) => ["plan", "report", "plan_destroy"].includes(run.action);

export const isMutation = (run: RunRecord) => run.action === "apply" || run.action === "destroy";
// Only a confirmed run records folders, so a folder row settles it.
export const mutationPhase = (run: RunRecord, folders: FolderRecord[]) => (folders.length ? "confirmation" : run.phase);

/** Only the step before the first folder records this reason. Any other run without folder rows stays unknown. */
export const stoppedBeforeFolders = (run: RunRecord, folders: FolderRecord[]) =>
  !folders.length && run.failure?.stage === "resolve";

export interface PlanTotals extends PlanCounts {
  note?: string;
}
export function planTotals(run: RunRecord, folders: FolderRecord[]): PlanTotals | undefined {
  return isPlan(run) ? addCounts(run, folders, folders.flatMap((folder) => folder.plan_counts ?? [])) : undefined;
}
/** Add up what an apply or destroy printed. Undefined means that no folder recorded totals, which is not zero. */
export function recordedTotals(run: RunRecord, folders: FolderRecord[]): PlanTotals | undefined {
  return addCounts(run, folders, folders.flatMap((folder) => folder.apply_result?.totals ?? []));
}
function addCounts(run: RunRecord, folders: FolderRecord[], counts: PlanCounts[]): PlanTotals | undefined {
  if (!counts.length) return;
  const expected = Math.max(folders.length, run.folder_count ?? 0);
  const sum = (key: keyof PlanCounts) => counts.reduce((total, count) => total + count[key], 0);
  const note =
    runState(run) === "in-progress"
      ? "So far"
      : counts.length < expected
        ? `${counts.length} of ${expected} folders`
        : undefined;
  return { add: sum("add"), change: sum("change"), destroy: sum("destroy"), note };
}

// True when newer checks cover every folder behind a drifted or unknown result.
export function resultRechecked(run: RunRecord, folders: FolderRecord[], superseded: (folder: FolderRecord) => boolean) {
  const result = finding(run);
  if ((result !== "Drifted" && result !== "Unknown") || runState(run) === "in-progress") return false;
  const open = folders.filter((folder) => finding(run, folder) !== "Clean");
  const explained = result === "Unknown" ? open.length > 0 : open.some((folder) => finding(run, folder) === "Drifted");
  return explained && open.every(superseded);
}

// The API creation key is the tie breaker. Never rebuild history from sorted or filtered rows.
export function indexRuns(runs: RunRecord[], foldersByRun: Map<string, FolderRecord[]>, historyIncomplete = false) {
  const histories = new Map<string, Row[]>();
  const rows: Row[] = [];
  const unresolved: Row[] = [];
  for (const run of runs) {
    const folders = (foldersByRun.get(run.run_id) ?? []).filter((folder) => !isConfigFailure(folder));
    const row: Row = { run, folders, target: runTarget(run, folders), key: run.run_id, execution: execution(run), result: finding(run) };
    rows.push(row);
    if (run.action !== "drift") continue;
    if (!folders.length) unresolved.push(row);
    const superseded = new Set(folders.filter((folder) => histories.has(targetKey(run, folder))));
    row.historical = folders.length > 0 && superseded.size === folders.length;
    row.rechecked = resultRechecked(run, folders, (folder) => superseded.has(folder));
    for (const folder of folders) {
      const key = targetKey(run, folder);
      const checks = histories.get(key) ?? [];
      checks.push(checkRow(run, folder, !!checks.length));
      histories.set(key, checks);
    }
    row.recencyUnknown = historyIncomplete && !row.historical && !row.rechecked;
  }
  const latest = Array.from(histories.values(), (checks) => ({ ...checks[0], checks }));
  return { rows, latest, histories, unresolved, historyIncomplete };
}

// A bookmarked run can precede the oldest cursor page in memory. Include its
// evidence without changing the latest check or the registry's display pages.
export function checksForSelection(checks: Row[] | undefined, run: RunRecord, folder: FolderRecord): Row[] | undefined {
  if (!checks?.length || run.action !== "drift" || checks.some((c) => c.run.run_id === run.run_id)) return checks;
  if (run.created_at >= checks.at(-1)!.run.created_at) return;
  return [...checks, checkRow(run, folder, true)];
}

export function useRegistry(scope: RunsSearch, enabled: boolean) {
  const { trigger_id = "", repo = "", cursor } = scope;
  const query = useInfiniteQuery({
    queryKey: ["runs", trigger_id, repo, cursor],
    enabled,
    initialPageParam: cursor,
    queryFn: ({ pageParam, signal }) => listRuns(trigger_id, repo, pageParam, signal),
    getNextPageParam: (page) => page.cursor,
    refetchInterval: (q) =>
      q.state.data?.pages.some((page) => page.runs.some((r) => runState(r) === "in-progress")) ? 5000 : false,
  });
  const now = serverNow(query.data?.pages[0]);
  const mutationsListed = query.data?.pages.every((page) => page.mutation_history);
  const runs =
    query.data?.pages
      .flatMap((page) => page.runs)
      .filter((run) => now === undefined || run.expire_ttl > now / 1000) ?? [];
  const folders = useQueries({
    queries: runs.map((run) => ({
      queryKey: ["folders", run.run_id, run.updated_at, run.status],
      queryFn: ({ signal }: { signal: AbortSignal }) => listFolders(run.run_id, signal),
      staleTime: runState(run) === "in-progress" ? 0 : Infinity,
      refetchInterval: runState(run) === "in-progress" ? 5000 : (false as const),
      enabled,
    })),
  });
  const byRun = new Map<string, FolderRecord[]>();
  runs.forEach((run, i) => {
    const records = folders[i].data?.folders;
    if (records) byRun.set(run.run_id, records);
  });
  const pending = folders.some((f) => f.isPending);
  const folderError = folders.find((f) => f.error)?.error;
  const historyIncomplete = query.isPending || !!query.error || !!cursor || pending || !!folderError;
  return {
    ...indexRuns(runs, byRun, historyIncomplete),
    query,
    now,
    mutationsListed,
    pending,
    folderError,
  };
}
export const RegistryContext = createContext<ReturnType<typeof useRegistry> | null>(null);
export const useActivity = () => useContext(RegistryContext)!;
