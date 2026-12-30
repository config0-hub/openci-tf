// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { createContext, useContext } from "react";
import { useInfiniteQuery, useQueries } from "@tanstack/react-query";
import { listFolders, listRuns, serverNow } from "./api";
import { runState, type FolderRecord, type RunRecord } from "./types";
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

export function pullRequest(run: RunRecord) {
  const target = run.notification_target;
  const number = target?.pr_number;
  if (
    target?.type !== "github_pr" ||
    !number ||
    !Number.isSafeInteger(number) ||
    number < 1 ||
    !/^[a-z0-9-]+\/[a-z0-9_.-]+$/i.test(run.repo_name) ||
    /\/\.{1,2}$/.test(run.repo_name)
  )
    return;
  return { number, url: `https://github.com/${run.repo_name}/pull/${number}` };
}

export function finding(run: RunRecord, folder?: FolderRecord) {
  if (run.action !== "drift") return;
  if (run.status !== "succeeded" || (folder && folder.status !== "succeeded")) return "Unknown";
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

// The API creation key is the tie breaker. Never rebuild history from sorted or filtered rows.
export function indexRuns(runs: RunRecord[], foldersByRun: Map<string, FolderRecord[]>, historyIncomplete = false) {
  const histories = new Map<string, Row[]>();
  const rows: Row[] = [];
  const unresolved: Row[] = [];
  for (const run of runs) {
    const folders = (foldersByRun.get(run.run_id) ?? []).filter((folder) => !isConfigFailure(folder));
    const target =
      run.pipeline || (folders.length === 1 && (run.folder_count ?? 1) === 1 ? folders[0].folder : run.trigger_id);
    const row: Row = { run, folders, target, key: run.run_id, execution: execution(run), result: finding(run) };
    rows.push(row);
    if (run.action !== "drift") continue;
    if (!folders.length) unresolved.push(row);
    let historical = folders.length > 0;
    for (const folder of folders) {
      const key = targetKey(run, folder);
      const checks = histories.get(key) ?? [];
      if (!checks.length) historical = false;
      checks.push(checkRow(run, folder, !!checks.length));
      histories.set(key, checks);
    }
    row.historical = historical;
    row.recencyUnknown = historyIncomplete && !historical;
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
    pending,
    folderError,
  };
}
export const RegistryContext = createContext<ReturnType<typeof useRegistry> | null>(null);
export const useActivity = () => useContext(RegistryContext)!;
