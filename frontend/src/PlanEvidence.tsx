// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useState } from "react";
import { infiniteQueryOptions, useInfiniteQuery } from "@tanstack/react-query";
import { Copy, Icon, PlanChanges } from "./Activity";
import { ApiError, getRunPlan } from "./api";
import {
  changeClass, changeSymbol, countActions, emptyListNote, fieldValue, isDestructive, keyed, planLine, replacementNote,
  selectChanges,
} from "./plan";
import type { ApplyResult, ChangeDetails, FieldChange, FolderRecord, RunRecord } from "./types";

const problems: Record<number, string> = {
  403: "The plan text is not available. Your access may not include it, or the stored file has expired.",
  404: "The stored plan text is missing or did not pass its check.",
  410: "The plan text has expired. Run a new plan to read it again.",
};
/** The API refused the plan itself. A network or service failure says nothing about the pages already read. */
const isRefusal = (error: unknown) => error instanceof ApiError && error.status in problems;

export function runPlanQueryOptions(runId: string, folder: FolderRecord) {
  const queryKey = ["run-plan", runId, folder.folder_id, folder.manifest_sha256 ?? folder.execution_id] as const;
  return infiniteQueryOptions({
    queryKey,
    queryFn: async ({ client, pageParam, signal }) => {
      try {
        return await getRunPlan(runId, folder.folder_id, pageParam, signal);
      } catch (error) {
        // A failed query keeps its pages. Drop them here, so no later failure can show them again.
        if (isRefusal(error)) client.getQueryCache().find({ queryKey })?.setState({ data: undefined });
        throw error;
      }
    },
    initialPageParam: 1,
    getNextPageParam: (page) => page.next_line,
    staleTime: Infinity,
    retry: false,
    // A failed query counts as stale. After a refusal only the reader asks again.
    refetchOnWindowFocus: ({ state }) => !isRefusal(state.error),
    refetchOnReconnect: ({ state }) => !isRefusal(state.error),
  });
}
/** One read serves both panes. Nothing is requested until `wanted`. */
export function usePlan(runId: string, folder: FolderRecord, wanted: boolean) {
  return useInfiniteQuery({ ...runPlanQueryOptions(runId, folder), enabled: wanted });
}
type Plan = ReturnType<typeof usePlan>;

/** The query keeps its pages for good, so every view asks this before it shows one. */
export function planExpired(plan: Plan, entryExpiry: string | undefined, now: number | undefined): boolean {
  if (plan.error instanceof ApiError && plan.error.status === 410) return true;
  if (now === undefined) return false;
  const expiries = [entryExpiry, ...(plan.data?.pages.map((page) => page.expires_at) ?? [])];
  return expiries.some((at) => !!at && Date.parse(at) <= now);
}

function PlanProblem({ plan }: { plan: Plan }) {
  if (!plan.error) return null;
  const known = plan.error instanceof ApiError ? problems[plan.error.status] : undefined;
  return (
    <div className="plan-problem" role="alert">
      <p className={known ? "warn" : "bad"}>{known ?? "The plan text could not be read."}</p>
      {!known && (
        <button
          className="btn"
          onClick={() => void (plan.data ? plan.fetchNextPage() : plan.refetch())}
        >
          Try again
        </button>
      )}
    </div>
  );
}

function Value({ field, side }: { field: FieldChange; side: "before" | "after" }) {
  const { text, literal } = fieldValue(field, side);
  return (
    <div>
      <dt>{side === "before" ? "Before" : "After"}</dt>
      <dd>{literal ? <code>{text}</code> : <em>{text}</em>}</dd>
    </div>
  );
}
const sequences: Record<string, string> = {
  delete_then_create: "The old resource is destroyed first. Then the new one is created.",
  create_then_delete: "The new resource is created first. Then the old one is destroyed.",
};
export function ChangeDetail({ change }: { change: ChangeDetails }) {
  const { fields, fields_omitted: omitted, reason, replace_order: sequence } = change;
  return (
    <div className="change-detail">
      {change.action === "replace" && (
        <p>{(sequence && sequences[sequence]) ?? "The plan did not record which one goes first."}</p>
      )}
      {reason && <p>Reason in the plan: {reason.replace(/^because /, "")}</p>}
      {fields?.map((field, i) => (
        <div className="field" key={i}>
          <h4>
            <code>{field.path}</code>
            {field.forces_replacement && <span className="forces">Forces replacement</span>}
          </h4>
          <dl>
            <Value field={field} side="before" />
            <Value field={field} side="after" />
          </dl>
        </div>
      ))}
      {!fields?.length && !omitted && <p>No field values were recorded. See Plan text.</p>}
      {!!omitted && (
        <p>
          {omitted} more field{omitted === 1 ? " is" : "s are"} not shown. See Plan text.
        </p>
      )}
    </div>
  );
}

const hints: Partial<Record<RunRecord["action"], string>> = {
  drift: "What applying the code would have done when this check ran. Before is what the check found.",
  plan_destroy: "What a confirmed destroy would remove. This preview removed nothing.",
};
export function Changes({
  run, folder, plan, readable: stored, isExpired, onRead,
}: {
  run: RunRecord;
  folder: FolderRecord;
  plan: Plan;
  readable: boolean;
  // Called at each render. This list redraws on its own, and a clock tick can be late.
  isExpired: () => boolean;
  onRead: () => void;
}) {
  const [query, setQuery] = useState("");
  const [destructive, setDestructive] = useState(false);
  const [opened, setOpened] = useState<ReadonlySet<string>>(new Set());
  const expired = isExpired();
  const readable = stored && !expired;
  const page = readable ? plan.data?.pages[0] : undefined;
  const details = page?.changes;
  const changes: ChangeDetails[] | undefined = details ?? folder.resource_changes;
  const incomplete = details ? !!page?.changes_omitted : !!folder.resource_changes_truncated;
  const counts = folder.plan_counts ?? page?.plan_counts;
  const canRead = readable && !page && !plan.error;
  const note = counts && replacementNote(counts, changes, !incomplete);
  const shown = changes && selectChanges(keyed(changes), query, destructive);
  const toggle = (key: string) => {
    const next = new Set(opened);
    if (!next.delete(key)) {
      next.add(key);
      onRead();
    }
    setOpened(next);
  };
  return (
    <div className="resource-changes">
      <h3>
        Resource changes
        {counts && counts.add + counts.change + counts.destroy > 0 && <PlanChanges counts={counts} />}
      </h3>
      {note && <p className="muted">{note}</p>}
      {!changes && <p>The resource list is unavailable for this check.</p>}
      {changes && !changes.length && !incomplete && (
        <p>
          {folder.drift_detected
            ? "Drift found, but no resource change was recorded. An output value may differ."
            : "No resource changes."}
        </p>
      )}
      {!!changes?.length && (
        <>
          <p>{hints[run.action] ?? "What this plan would do. This run changed nothing."}</p>
          <p className="kinds" aria-label={incomplete ? "Changes in this incomplete list" : "Changes by action"}>
            {countActions(changes).map(([action, count]) => (
              <span key={action}>
                <b>{count}</b> {action}
              </span>
            ))}
          </p>
          <div className="change-tools">
            <label className="search">
              <Icon name="search" />
              <input
                type="search"
                aria-label={`Search changes in ${folder.folder}`}
                placeholder="Search address or action"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
            <button className="btn" aria-pressed={destructive} onClick={() => setDestructive(!destructive)}>
              <Icon name="filter" />
              Deletions and replacements only
            </button>
            <span role="status" className="muted">
              {shown!.length} of {changes.length} {incomplete ? "listed" : "shown"}
            </span>
          </div>
          {shown!.length ? (
            <ul>
              {shown!.map((change) => {
                const open = opened.has(change.key);
                const expandable = !!details || readable;
                const line = (
                  <>
                    <span className={changeClass(change.action)}>
                      <span aria-hidden="true">{changeSymbol(change.action, change.replace_order)}</span>
                      <span>{change.action}</span>
                    </span>
                    <code>{change.address}</code>
                  </>
                );
                return (
                  <li key={change.key} data-destructive={isDestructive(change.action) || undefined}>
                    {expandable ? (
                      <button className="change" aria-expanded={open} onClick={() => toggle(change.key)}>
                        {line}
                        <Icon name="chevron-down" />
                      </button>
                    ) : (
                      <div className="change">{line}</div>
                    )}
                    {open && details && <ChangeDetail change={change} />}
                    {open && readable && plan.isFetching && !page && <p className="change-detail" role="status">Loading details…</p>}
                    {open && !expired && !page && <PlanProblem plan={plan} />}
                    {open && page && !details && <p className="change-detail">No details could be read. See Plan text.</p>}
                  </li>
                );
              })}
            </ul>
          ) : (
            <p role="status">
              {emptyListNote(destructive && !query.trim(), incomplete, counts)}
            </p>
          )}
        </>
      )}
      {incomplete && (
        <p className="warn">
          This list is incomplete.{" "}
          {details
            ? `${page!.changes_omitted} more ${page!.changes_omitted === 1 ? "resource is" : "resources are"} not shown.`
            : "At least one resource is not shown."}
          {counts ? ` The plan counts ${counts.destroy} to destroy, replacements included.` : ""}
        </p>
      )}
      {!expired && !opened.size && <PlanProblem plan={plan} />}
      {expired && (!!opened.size || !!plan.data || !!plan.error) && <p className="warn">{problems[410]}</p>}
      {canRead && (!changes || incomplete) && (
        <button className="btn" disabled={plan.isFetching} onClick={onRead}>
          {plan.isFetching ? "Loading…" : "Read changes from the plan"}
        </button>
      )}
    </div>
  );
}

export function PlanText({ plan, folder, expired }: { plan: Plan; folder: FolderRecord; expired: boolean }) {
  if (expired) return <div className="plan-text"><p className="warn">{problems[410]}</p></div>;
  const pages = plan.data?.pages;
  const text = pages?.map((page) => page.text).join("\n");
  return (
    <div className="plan-text">
      {plan.isFetching && !pages && <p role="status">Loading plan text…</p>}
      {text !== undefined && (
        <>
          <p className="plan-source">
            <span>Checked against the recorded SHA-256. Secret-looking values are hidden.</span>
            {!plan.hasNextPage && <Copy value={text} label="plan text" />}
          </p>
          <pre tabIndex={0} role="region" aria-label={`Plan text for ${folder.folder}`}>
            {text.split("\n").map((line, i) => (
              <span key={i} className={planLine(line)}>
                {line + "\n"}
              </span>
            ))}
          </pre>
        </>
      )}
      <PlanProblem plan={plan} />
      {plan.hasNextPage && !plan.error && (
        <button className="btn" disabled={plan.isFetchingNextPage} onClick={() => void plan.fetchNextPage()}>
          {plan.isFetchingNextPage ? "Loading…" : "Load more of the plan"}
        </button>
      )}
    </div>
  );
}

const operationWords: Record<string, string> = {
  completed: "Completed",
  failed: "Failed, may be partly done",
  uncertain: "Started, no result printed",
};
/** What a mutation recorded while it ran. This is never filled in from the plan. */
export function AppliedChanges({ run, result }: { run: RunRecord; result?: ApplyResult }) {
  return (
    <section className="resource-changes">
      <h3>
        Recorded {run.action} result
        {result?.totals && <PlanChanges counts={result.totals} applied />}
      </h3>
      {!result && (
        <p className="warn">
          No checked output was recorded, so the outcome is unknown. Check the target state before you repeat the {run.action}.
        </p>
      )}
      {result && !result.totals && <p className="warn">The {run.action} did not print final totals.</p>}
      {result?.completed && (
        <p className="kinds">
          {Object.entries(result.completed).map(([action, count]) => (
            <span key={action}>
              <b>{count}</b> {action} completed
            </span>
          ))}
        </p>
      )}
      {!!result?.operations?.length && (
        <ul>
          {result.operations.map(({ address, action, status }, i) => (
            <li key={i}>
              <div className="change">
                <span className={changeClass(action)}>
                  <span aria-hidden="true">{changeSymbol(action)}</span>
                  <span>{action}</span>
                </span>
                <code>{address}</code>
                <span className={status === "completed" ? "ok" : status === "failed" ? "bad" : "warn"}>
                  {operationWords[status] ?? "Unknown result"}
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
      {result && !result.operations && <p>Your access does not include the resource names.</p>}
      {result?.operations_truncated && <p className="warn">This list is incomplete. At least one operation is not shown.</p>}
    </section>
  );
}
