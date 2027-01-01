// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useEffect, useState } from "react";
import { queryOptions, useQueries, useQuery } from "@tanstack/react-query";
import { Link, useLocation, useParams, useSearch } from "@tanstack/react-router";
import { getRunManifest, getRunRegistryDetail, readArtifact } from "./api";
import type { ArtifactEntry, FolderRecord, RunRecord, UnmergedApply } from "./types";
import { runState } from "./types";
import {
  Checks, Copy, executionWord, findingWord, Icon, PlanChanges, RunIcon, Source, Status, utc, verb,
} from "./Activity";
import {
  checksForSelection, execution, finding, folderAnchor, folderLocked, isConfigFailure, isPlan, pullRequest,
  pullRequestUrl, resultRechecked, runTarget, targetKey, useActivity,
} from "./registry";

const dateTime = new Intl.DateTimeFormat("en-GB", {
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  timeZone: "UTC",
  hour12: false,
});
export function runRegistryDetailQueryOptions(runId: string) {
  return queryOptions({
    queryKey: ["run-detail-registry", runId] as const,
    queryFn: () => getRunRegistryDetail(runId),
    refetchInterval: (query) =>
      query.state.data && runState(query.state.data.run) === "in-progress" ? 5_000 : false,
  });
}

export function runManifestQueryOptions(runId: string, record: FolderRecord) {
  const digest = record.manifest_sha256 || record.manifest_s3_uri;
  if (!digest) throw new Error("manifest query requires a checksum or S3 URI");
  return queryOptions({
    queryKey: ["run-manifest", runId, record.folder_id, digest] as const,
    queryFn: () => getRunManifest(runId, record.folder_id),
    staleTime: Infinity,
  });
}

function useServerClock(offsetMs: number | undefined): number | undefined {
  const [clientNow, setClientNow] = useState(Date.now);
  useEffect(() => {
    const interval = window.setInterval(() => setClientNow(Date.now()), 1_000);
    return () => window.clearInterval(interval);
  }, []);
  return offsetMs === undefined ? undefined : clientNow + offsetMs;
}

function bytes(value: number): string {
  if (value < 1_024) return `${value} B`;
  if (value < 1_048_576) return `${(value / 1_024).toFixed(1)} KB`;
  return `${(value / 1_048_576).toFixed(1)} MB`;
}

const earlierState: Record<UnmergedApply["pr_state"], string> = {
  open: "It was open and not merged when this run finished.",
  closed: "It was closed without merging when this run finished.",
  unknown: "Its merge status could not be checked when this run finished.",
};

function UnmergedApplyWarning({ run, folder }: { run: RunRecord; folder: FolderRecord }) {
  const earlier = folder.unmerged_apply;
  if (!earlier) return null;
  const url = pullRequestUrl(run.repo_name, earlier.pr_number);
  const name = "PR #" + earlier.pr_number;
  const destroys = folder.plan_counts?.destroy;
  const isDestroy = ["plan_destroy", "destroy"].includes(run.action);
  return (
    <div className="banner warn" role="note">
      <div>
        <p>
          <strong>Another pull request applied to this Terraform state.</strong>{" "}
          {url ? <a href={url} target="_blank" rel="noopener noreferrer"><u>{name}</u></a> : name}
          {earlier.title && " · " + earlier.title}
          {earlier.author && " · PR author " + earlier.author}
          {" · applied " + dateTime.format(earlier.applied_at * 1_000) + " UTC"}
        </p>
        <p>
          {earlierState[earlier.pr_state]}{" "}
          {isDestroy
            ? "If confirmed, a destroy can remove resources from the earlier pull request, even after that pull request is merged."
            : "If this branch lacks those changes, this plan can remove or revert them."}
          {destroys ? ` The plan counts ${destroys} to destroy, replacements included.` : ""}
        </p>
        <p>
          {isDestroy
            ? "Review the planned deletions. Do not confirm the destroy if those resources should stay."
            : "Review the earlier pull request. If its changes should stay, merge them, update this branch and plan again."}{" "}
          The PR author is not necessarily the person who applied.
        </p>
      </div>
    </div>
  );
}

// The artifact route rejects paths and only exposes these inline files.
const inlineFiles = new Set([
  "init.out", "validate.out", "drift.json", "tfsec.json", "tfsec.output",
  "infracost.json", "infracost.output", "plan.tfplan.sha256", "plan-metadata.json",
]);

function Artifact({
  entry,
  runId,
  folderId,
  now,
}: {
  entry: ArtifactEntry;
  runId: string;
  folderId: string;
  now?: number;
}) {
  const [open, setOpen] = useState(false);
  const expired = now !== undefined && Date.parse(entry.expires_at) <= now;
  const binary = entry.name.endsWith(".tfplan");
  const inline = inlineFiles.has(entry.name) && (entry.name.endsWith(".json") || entry.content_type === "text/plain");
  const query = useQuery({
    queryKey: ["artifact", runId, folderId, entry.name, entry.checksum],
    queryFn: () => readArtifact(runId, folderId, entry.name),
    enabled: open && inline && !expired,
    retry: false,
  });
  const value = query.data;
  const text =
    !entry.name.endsWith(".json") &&
    value &&
    typeof value === "object" &&
    "body" in value &&
    typeof value.body === "string"
      ? value.body
      : JSON.stringify(value, null, 2);
  return (
    <details>
      <summary>
        <Icon name="file-text" />
        <code>{entry.name}</code>
        <small>{bytes(entry.size)}</small>
        <Icon name="chevron-down" />
      </summary>
      <div className="artifact">
        <dl className="record">
          <div>
            <dt>SHA256</dt>
            <dd>
              <code>{entry.checksum}</code>
            </dd>
          </div>
          <div>
            <dt>Expires</dt>
            <dd>{dateTime.format(Date.parse(entry.expires_at))} UTC</dd>
          </div>
          {binary && !expired && (
            <div>
              <dt>Plan pointer</dt>
              <dd>
                <code>{entry.s3_uri}</code>
              </dd>
            </div>
          )}
        </dl>
        {now === undefined && <p>Expiry unavailable without the server clock.</p>}
        {expired ? (
          <p className="warn">{binary ? "Plan expired. Run a new plan." : "Artifact expired."}</p>
        ) : (
          inline && (
            <>
              <button className="btn" aria-expanded={open} onClick={() => setOpen(!open)}>
                {open ? "Hide" : "View"} output
              </button>
              {open &&
                (query.error ? (
                  <p className="bad" role="alert">
                    {query.error.message}
                  </p>
                ) : query.isPending ? (
                  <p>Loading…</p>
                ) : (
                  <pre>{text}</pre>
                ))}
            </>
          )
        )}
      </div>
    </details>
  );
}

function FolderHistory({ run, folder }: { run: RunRecord; folder: FolderRecord }) {
  const { histories, rows, historyIncomplete } = useActivity();
  const search = useSearch({ from: "/runs/$runId" });
  if (historyIncomplete) return null;
  const key = targetKey(run, folder);
  const checks = checksForSelection(histories.get(key), run, folder);
  const newest = rows.find(
    (row) => row.run.created_at >= run.created_at && row.folders.some((f) => targetKey(row.run, f) === key),
  );
  if (!checks && (!newest || newest.run.run_id === run.run_id)) return null;
  const current = checks?.[0];
  return (
    <div className="drift folder-history">
      {current && checks && (
        <>
          <h3>Drift history · older to latest</h3>
          <Checks checks={checks} selected={run.run_id} />
          {current.run.run_id !== run.run_id && (
            <Link
              className="link"
              to="/runs/$runId"
              params={{ runId: current.run.run_id }}
              hash={current.hash}
              search={search}
            >
              Latest drift check · {current.result}
              <Icon name="arrow-right" />
            </Link>
          )}
        </>
      )}
      {newest && newest.run.run_id !== run.run_id && newest.run.run_id !== current?.run.run_id && (
        <Link
          className="link"
          to="/runs/$runId"
          params={{ runId: newest.run.run_id }}
          hash={folderAnchor(folder)}
          search={search}
        >
          Latest run · {verb(newest.run)}
          <Icon name="arrow-right" />
        </Link>
      )}
    </div>
  );
}

const actionLooks: Record<string, string> = {
  create: "o0", update: "o1", delete: "o2", replace: "o2",
};
function ResourceChanges({ folder }: { folder: FolderRecord }) {
  const { resource_changes: changes, resource_changes_truncated: truncated, plan_counts: counts } = folder;
  if (!changes && folder.status !== "succeeded") return null;
  return (
    <section className="resource-changes">
      <h3>
        Resource changes
        {counts && counts.add + counts.change + counts.destroy > 0 && <PlanChanges counts={counts} />}
      </h3>
      {!changes ? (
        <p>The resource list is unavailable for this check.</p>
      ) : changes.length ? (
        <>
          <p>What Terraform would do to bring these resources back to the code.</p>
          <ul>
            {changes.map(({ address, action }, i) => (
              <li key={i}>
                <span className={"op " + (actionLooks[action] ?? "zero")}>{action}</span>
                <code>{address}</code>
              </li>
            ))}
          </ul>
        </>
      ) : (
        !truncated && (
          <p>
            {folder.drift_detected
              ? "Drift found, but no resource change was recorded. An output value may differ."
              : "No resource changes."}
          </p>
        )
      )}
      {truncated && <p className="warn">This list is incomplete. At least one resource is not shown.</p>}
    </section>
  );
}

export function RunDetail() {
  const { runId } = useParams({ from: "/runs/$runId" });
  const search = useSearch({ from: "/runs/$runId" });
  const detail = useQuery(runRegistryDetailQueryOptions(runId));
  const records = detail.data?.folders.filter((f) => f.manifest_s3_uri) ?? [];
  const manifests = useQueries({ queries: records.map((f) => runManifestQueryOptions(runId, f)) });
  const byFolder = new Map(records.map((f, i) => [f.folder_id, manifests[i]]));
  const now = useServerClock(detail.data?.clockOffsetMs);
  const { histories, rows, query, pending, folderError, historyIncomplete } = useActivity();
  const hash = useLocation({ select: (location) => location.hash });
  const anchor = detail.data?.folders.some((folder) => folderAnchor(folder) === hash) ? hash : undefined;
  const loading = query.isPending || pending || manifests.some((manifest) => manifest.isPending);
  useEffect(() => {
    if (anchor) document.getElementById(anchor)?.focus({ preventScroll: true });
  }, [runId, anchor]);
  useEffect(() => {
    if (!anchor) return;
    // The shell resets scroll and earlier folders grow as history and manifests arrive.
    const frame = requestAnimationFrame(() => {
      const heading = document.getElementById(anchor);
      if (heading && heading === document.activeElement) heading.scrollIntoView();
    });
    return () => cancelAnimationFrame(frame);
  }, [runId, anchor, loading]);
  const back = (
    <Link className="link" to="/" search={search}>
      <Icon name="arrow-left" />
      Back to {search.view ? "Drift" : "Runs"}
    </Link>
  );
  if (detail.isPending)
    return (
      <main className="frame">
        {back}
        <p role="status">Loading run…</p>
      </main>
    );
  if (detail.error)
    return (
      <main className="frame">
        {back}
        <section className="abnormal-block" role="alert">
          <h1>Run unavailable</h1>
          <pre>{detail.error.message}</pre>
          <button className="btn" onClick={() => void detail.refetch()}>
            Retry
          </button>
        </section>
      </main>
    );
  const { run } = detail.data;
  const configFailure = detail.data.folders.find(isConfigFailure);
  const folders = detail.data.folders.filter((folder) => !isConfigFailure(folder));
  const result = finding(run);
  // Detail can resolve a target even when its folder read failed in the registry.
  const missingIndex = historyIncomplete ? rows.findIndex((row) => row.run.run_id === runId && !row.folders.length) : -1;
  const newerRuns = missingIndex < 0 ? undefined : new Set(rows.slice(0, missingIndex).map((row) => row.run.run_id));
  const pastFolders = new Set(
    folders.filter((folder) => {
      if (run.action !== "drift") return false;
      const history = histories.get(targetKey(run, folder));
      if (!history?.length) return false;
      if (newerRuns) return newerRuns.has(history[0].run.run_id);
      const checks = checksForSelection(history, run, folder);
      return checks?.some((c) => c.run.run_id === runId && c.historical);
    }),
  );
  const historical = folders.length > 0 && pastFolders.size === folders.length;
  const unknownRecency = result && historyIncomplete ? "Recency unknown" : undefined;
  const rechecked = resultRechecked(run, folders, (folder) => pastFolders.has(folder));
  const recency = historical ? "Historical check" : rechecked ? "Newer check exists" : unknownRecency;
  return (
    <main className="frame detail" key={runId}>
      <div className="crumb">
        {back}
        <span className="runid">
          Run ID <code>{runId}</code>
          <Copy value={runId} label="run ID" />
        </span>
      </div>
      <div className="detailtitle">
        <RunIcon run={run} />
        <h1>
          {verb(run)}
          <span className="divide">/</span>
          {runTarget(run, folders)}
        </h1>
        <div className={recency ? "verdict past-result" : "verdict"}>
          {recency && (
            <span className="selection-age">
              <Icon name="history" />
              {recency}
            </span>
          )}
          {result && <Status label={result}>{findingWord(result)}</Status>}
          <Status label={execution(run)}>{executionWord(run, execution(run))}</Status>
        </div>
        <div className="runwhen">
          <Icon name="clock-3" />
          {utc(run.created_at)}
        </div>
      </div>
      <dl className="facts panel">
        <div>
          <dt>Repository</dt>
          <dd>
            <Icon name="github" />
            {run.repo_name}
          </dd>
        </div>
        <div>
          <dt>Pinned commit</dt>
          <dd>
            <code>{run.commit_hash}</code>
            <Copy value={run.commit_hash} label="commit SHA" />
          </dd>
        </div>
        {pullRequest(run) && (
          <div>
            <dt>Pull request</dt>
            <dd>
              <Source run={run} />
            </dd>
          </div>
        )}
        <div>
          <dt>Trigger</dt>
          <dd>{run.trigger_id}</dd>
        </div>
        <div>
          <dt>Retained to</dt>
          <dd>{utc(run.expire_ttl)}</dd>
        </div>
      </dl>
      <div className="detailgrid">
        <section className="panel review">
          <div className="sectionhead">
            <h2>Folder evidence</h2>
            <span>{folders.length} recorded</span>
          </div>
          <div id="pane">
            {result === "Unknown" && <p className="banner warn">No conclusive drift result for this run.</p>}
            {configFailure && (
              <pre className="banner bad">{configFailure.outcome?.error ?? "Configuration resolution failed"}</pre>
            )}
            {!folders.length && <p>No folder executions recorded.</p>}
            {folders.map((folder) => {
              const request = byFolder.get(folder.folder_id);
              const manifest = request?.data;
              const error = manifest?.failure_reason ?? folder.outcome?.error;
              const locked = folderLocked(run, folder);
              const check = finding(run, folder);
              const age = pastFolders.has(folder) ? "Historical" : unknownRecency;
              const counts = isPlan(run) && folder.plan_counts;
              const state = locked ? "Skipped" : execution(folder);
              const output = run.action === "drift" ? "drift.json" : "tf/plan.out";
              return (
                <article key={folder.folder_id} className="folder-evidence">
                  <div className={"summary" + (age ? " past-result" : "")}>
                    <h2 id={folderAnchor(folder)} tabIndex={-1}>{folder.folder}</h2>
                    <div>
                      {age && <small>{age}</small>}
                      {counts && <PlanChanges counts={counts} />}
                      {check && <Status label={check}>{findingWord(check)}</Status>}
                      <Status label={state}>{executionWord(run, state)}</Status>
                    </div>
                  </div>
                  <p>
                    {folder.account_id && "Account " + folder.account_id + " · "}
                    {locked ? "Folder locked" : "Attempt " + (folder.attempt + 1)}
                    {run.pipeline &&
                      folder.step_index &&
                      " · Step " + folder.step_index + (run.step_count ? " of " + run.step_count : "")}
                  </p>
                  {error && <pre className="banner bad">{error}</pre>}
                  <UnmergedApplyWarning run={run} folder={folder} />
                  {folder.checks?.map((item, i) => (
                    <p className="banner" key={i}>
                      {[item.kind, item.status, item.name, item.message, item.resource].filter(Boolean).join(" · ")}
                    </p>
                  ))}
                  {run.action === "drift" && !locked && <ResourceChanges folder={folder} />}
                  <FolderHistory run={run} folder={folder} />
                  {request?.isPending && <p>Loading manifest…</p>}
                  {request?.error && (
                    <div role="alert">
                      <p className="bad">Manifest unavailable · {request.error.message}</p>
                      <button className="btn" onClick={() => void request.refetch()}>
                        Retry manifest
                      </button>
                    </div>
                  )}
                  {manifest && (
                    <>
                      <h3>Artifacts · {dateTime.format(Date.parse(manifest.generated_at))} UTC</h3>
                      {now !== undefined &&
                        manifest.entries.some(
                          (e) => e.name.endsWith(".tfplan") && Date.parse(e.expires_at) <= now,
                        ) && <p className="banner warn">Plan expired. Run a new plan.</p>}
                      <p className="filed">
                        {["init.out", "validate.out", output].map((name) => (
                          <span key={name}>
                            {name} · {manifest.entries.some((e) => e.name === name) ? "FILED" : "NOT FILED"}
                          </span>
                        ))}
                      </p>
                      <div className="operations">
                        {manifest.entries.map((entry) => (
                          <Artifact
                            key={entry.name}
                            entry={entry}
                            runId={runId}
                            folderId={folder.folder_id}
                            now={now}
                          />
                        ))}
                      </div>
                    </>
                  )}
                </article>
              );
            })}
            {(query.error || folderError) && (
              <p role="alert">Target history unavailable. {(query.error ?? folderError)?.message}</p>
            )}
            {query.hasNextPage && (
              <button className="btn older" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
                Load older history
              </button>
            )}
          </div>
        </section>
        <aside>
          <section className="timeline panel">
            <div className="sectionhead">
              <h2>Timeline</h2>
              <span>UTC</span>
            </div>
            <ol>
              {[
                [run.created_at, "Accepted"],
                ...folders
                  .map((f) => [f.updated_at, f.folder + " · " + (folderLocked(run, f) ? "Skipped · Folder locked" : executionWord(run, execution(f)))])
                  .sort(([a], [b]) => Number(a) - Number(b)),
                [run.updated_at, executionWord(run, execution(run))],
              ].map(([at, name], i) => (
                <li key={i}>
                  <Icon name="circle-dot" />
                  <div>
                    {name}
                    <code>{utc(Number(at))}</code>
                  </div>
                </li>
              ))}
            </ol>
          </section>
          <section className="next panel">
            <h2>Review on GitHub</h2>
            <p>Apply and destroy require a separate request and confirmation on the pull request.</p>
            <Source run={run} />
          </section>
        </aside>
      </div>
    </main>
  );
}
