// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { Link, useSearch } from "@tanstack/react-router";
import { useState, type ReactNode } from "react";
import { isMutation, mutationPhase, planTotals, pullRequest, recordedTotals, type PlanTotals, type Row } from "./registry";
import { driftResultNote, runState, stateMarks, stateWords, type RunRecord } from "./types";

export function Icon({ name, size = 16 }: { name: string; size?: number }) {
  return (
    <svg width={size} height={size} aria-hidden="true">
      <use href={`/icons.svg#${name}`} />
    </svg>
  );
}
export function Brand() {
  return (
    <div className="brand">
      <img src="/favicon.svg" alt="" />
      OpenCI
    </div>
  );
}
export function Copy({ value, label }: { value: string; label: string }) {
  const [message, set] = useState("");
  if (!navigator.clipboard) return null;
  return (
    <>
      <button
        className="iconbtn copy"
        title={message || "Copy " + label}
        aria-label={"Copy " + label}
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(value);
            set("Copied");
          } catch {
            set("Copy unavailable");
          }
        }}
      >
        <Icon name={message === "Copied" ? "clipboard-check" : "copy"} size={14} />
      </button>
      <span role="status" className={message === "Copy unavailable" ? "bad" : "sr"}>
        {message}
      </span>
    </>
  );
}
export const verb = (run: RunRecord) =>
  run.action[0].toUpperCase() + run.action.slice(1).replaceAll("_", " ") + (run.phase === "request" ? " request" : "");
export function RunIcon({ run }: { run: RunRecord }) {
  const drift = run.action === "drift";
  return (
    <span className={"type-icon " + (drift ? "dr" : "pl")}>
      <Icon name={drift ? "radar" : "file-diff"} size={19} />
    </span>
  );
}
export function Source({ run }: { run: RunRecord }) {
  const pr = pullRequest(run);
  return pr ? (
    <a href={pr.url} className="link" target="_blank" rel="noopener noreferrer">
      <Icon name="git-pull-request" size={14} />#{pr.number}
    </a>
  ) : null;
}
export const utc = (epoch: number) => new Date(epoch * 1000).toISOString().slice(0, 19).replace("T", " ") + " UTC";
export function Age({ run, now }: { run: RunRecord; now?: number }) {
  const minutes = now === undefined ? undefined : Math.floor((now / 1000 - run.created_at) / 60);
  return (
    <time title={utc(run.created_at)} dateTime={new Date(run.created_at * 1000).toISOString()}>
      {minutes === undefined || minutes < 0
        ? utc(run.created_at).slice(0, 10)
        : minutes < 1
          ? "Just now"
          : minutes < 60
            ? minutes + " min ago"
            : minutes < 1440
              ? Math.floor(minutes / 60) + " hr ago"
              : Math.floor(minutes / 1440) + " d ago"}
    </time>
  );
}
const looks = {
  Completed: ["done", "circle-check"],
  Failed: ["bad", "x"],
  "In progress": ["busy", "loader-circle"],
  Unknown: ["neutral", "circle-question-mark"],
  Skipped: ["neutral", "circle-slash"],
  Clean: ["ok", "check"],
  Drifted: ["warn", "triangle-alert"],
};
type Label = keyof typeof looks;
export function Status({ label, children = label }: { label: Label; children?: string }) {
  const [kind, icon] = looks[label];
  return (
    <span className={"status " + kind}>
      <span className="sig">
        <Icon name={icon} />
      </span>
      {children}
    </span>
  );
}
// List has a column for each. Map and detail put both side by side, so the words must differ.
const checkWords: Partial<Record<Label, string>> = {
  Completed: "Check finished",
  Failed: "Check failed",
  "In progress": "Checking",
  Skipped: "Check skipped",
  Unknown: "Check status unknown",
};
// A finished request only posted a prompt. It must never read as a finished apply or destroy.
const requestWords: Partial<Record<Label, string>> = {
  Completed: "Confirmation requested",
  Failed: "Request stopped",
  "In progress": "Checking request",
  Skipped: "Request skipped",
  Unknown: "Request status unknown",
};
export const executionWord = (run: RunRecord, label: Label) =>
  (run.action === "drift" && checkWords[label]) || (run.phase === "request" && requestWords[label]) || label;
/** The word beside a separate result. Only a request needs its own. */
export const listWord = (run: RunRecord, label: Label) => (run.phase === "request" ? executionWord(run, label) : label);
export const findingWord = (label: Label) =>
  label === "Drifted" ? "Drift found" : label === "Unknown" ? "Drift unknown" : label;

export function PlanChanges({ counts, applied }: { counts: PlanTotals; applied?: boolean }) {
  const { add, change, destroy, note } = counts;
  const empty = !note && !add && !change && !destroy;
  return (
    <span className="numbers">
      {empty ? (
        "No changes"
      ) : (
        <>
          <span className="sr">
            {applied
              ? `${add} added, ${change} changed, ${destroy} destroyed`
              : `${add} to add, ${change} to change, ${destroy} to destroy`}
          </span>
          {[`+${add}`, `~${change}`, `-${destroy}`].map((text, i) => (
            <span key={i} aria-hidden="true" className={"op " + ([add, change, destroy][i] ? "o" + i : "zero")}>
              {text}
            </span>
          ))}
        </>
      )}
      {note && <small>{note}</small>}
    </span>
  );
}
export const resultAge = (row: Pick<Row, "historical" | "rechecked" | "recencyUnknown">) =>
  row.historical ? "Historical" : row.rechecked ? "Newer check exists" : row.recencyUnknown ? "Recency unknown" : undefined;
export function Result({ row, words }: { row: Row; words?: boolean }) {
  if (row.result) {
    const status = <Status label={row.result}>{words ? findingWord(row.result) : row.result}</Status>;
    const age = resultAge(row);
    return age ? (
      <span className="past-result">
        {status}
        <small>{age}</small>
      </span>
    ) : (
      status
    );
  }
  if (isMutation(row.run)) {
    const applied = recordedTotals(row.run, row.folders);
    if (applied) return <PlanChanges counts={applied} applied />;
    const request = mutationPhase(row.run, row.folders) === "request";
    const active = runState(row.run) === "in-progress";
    return <span className="muted">{request ? "No change made" : active ? "No result yet" : "No totals recorded"}</span>;
  }
  const totals = planTotals(row.run, row.folders);
  if (totals) return <PlanChanges counts={totals} />;
  const count = row.run.folder_count ?? row.folders.length;
  return count ? (
    <span className="muted">
      {count} folder{count === 1 ? "" : "s"}
    </span>
  ) : null;
}
export function RunLink({
  row,
  children,
  className = "open",
}: {
  row: Row;
  children: ReactNode;
  className?: string;
}) {
  const search = useSearch({ strict: false });
  return (
    <Link
      to="/runs/$runId"
      params={{ runId: row.run.run_id }}
      search={search}
      hash={row.hash}
      className={className}
      aria-label={[
        row.historical ? "Historical check" : verb(row.run),
        row.target,
        row.result,
        !row.historical && resultAge(row),
        listWord(row.run, row.execution),
        row.run.run_id,
      ]
        .filter(Boolean)
        .join(" · ")}
    >
      {children}
    </Link>
  );
}
export function Checks({ checks, selected }: { checks: Row[]; selected?: string }) {
  const search = useSearch({ strict: false });
  return (
    <div className="strip" role="group" aria-label="Checks, oldest to newest">
      {checks
        .slice(0, selected ? undefined : 4)
        .reverse()
        .map(({ run, result, historical, execution, hash }) => {
          const label = [
            historical ? "Historical check" : "Latest drift check",
            utc(run.created_at),
            result,
            execution,
          ].join(" · ");
          const [kind, icon] = looks[result!];
          return (
            <Link
              key={run.run_id}
              to="/runs/$runId"
              search={search}
              params={{ runId: run.run_id }}
              hash={hash}
              title={label}
              aria-label={label}
              data-latest={!historical || undefined}
              className={kind}
              data-selected={selected === run.run_id || undefined}
            >
              <Icon name={icon} size={14} />
            </Link>
          );
        })}
    </div>
  );
}
export function RunStateEvidence({ run }: { run: Pick<RunRecord, "action" | "status" | "drift_detected"> }) {
  const state = runState(run);
  const note = driftResultNote(run);
  return (
    <span className="state-evidence">
      <span className="state-word" aria-label={`Run state: ${stateWords[state]}`}>
        <b aria-hidden="true">{stateMarks[state]}</b>
        {stateWords[state]}
      </span>
      {note && <em className="drift-result-note">{note}</em>}
    </span>
  );
}
