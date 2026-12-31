// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RunDetail, runManifestQueryOptions, runRegistryDetailQueryOptions } from "./RunDetail";
import { RunsIndex } from "./RunsIndex";
import { PipelinesPage } from "./PlaceholderScreens";
import { indexRuns, type RunsSearch } from "./registry";
import type { FolderRecord, RunRecord } from "./types";

vi.mock("@tanstack/react-router", () => ({
  useParams: () => ({ runId: "run" }),
  useSearch: () => search,
  useNavigate: () => vi.fn(),
  useLocation: () => "",
  Link: "a",
}));
vi.mock("./registry", async (load) => ({
  ...await load<typeof import("./registry")>(),
  useActivity: () => ({ ...activity, query: {} }),
}));

let search: RunsSearch = {};
let activity: ReturnType<typeof indexRuns> & { pending?: boolean; folderError?: Error } = indexRuns([], new Map());

const folder: FolderRecord = {
  folder: "infra/a", folder_id: "aW5mcmEvYQ", account_id: "123456789012",
  execution_id: "run.a.0", attempt: 0, status: "in_progress", updated_at: 2, expire_ttl: 300,
};
function detail(selection: string | RunRecord, folders: FolderRecord[], names: string[] = []) {
  vi.stubGlobal("navigator", {});
  const run: RunRecord = typeof selection === "string" ? {
    run_id: "run", repo_name: "org/repo", trigger_id: "prod", action: "plan",
    commit_hash: "a".repeat(40), status: selection, created_at: 1, updated_at: 2, expire_ttl: 300,
  } : selection;
  const client = new QueryClient();
  client.setQueryData(runRegistryDetailQueryOptions(run.run_id).queryKey, { run, folders });
  if (names.length) {
    client.setQueryData(runManifestQueryOptions(run.run_id, folders[0]).queryKey, {
      execution_id: folders[0].execution_id, action: run.action,
      manifest_s3_uri: folders[0].manifest_s3_uri!, manifest_sha256: "b".repeat(64),
      generated_at: "2026-08-10T12:00:00Z",
      entries: names.map((name) => ({
        name, content_type: name.endsWith(".json") ? "application/json" : "text/plain",
        s3_uri: "s3://tmp/" + name, checksum: "a".repeat(64),
        size: 10, expires_at: "2099-01-02T00:00:00Z",
      })),
    });
  }
  const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
  client.clear();
  return html;
}
afterEach(() => {
  vi.unstubAllGlobals();
  search = {};
  activity = indexRuns([], new Map());
});

it("keeps pipeline evidence visible while folder history loads, fails and recovers", () => {
  vi.stubGlobal("navigator", {});
  const run: RunRecord = {
    run_id: "run", repo_name: "org/app", trigger_id: "prod", action: "drift", pipeline: "data/primary",
    commit_hash: "a".repeat(40), status: "succeeded", drift_detected: false, created_at: 1, updated_at: 2, expire_ttl: 300,
  };
  const newer = { ...run, run_id: "new", pipeline: undefined, drift_detected: true };
  const selected = [{ ...folder, status: "succeeded", drift_detected: false }];
  const folders = new Map([[run.run_id, selected]]);
  activity = { ...indexRuns([newer, run], folders, true), pending: true };
  const loading = renderToStaticMarkup(<PipelinesPage />);
  expect(loading).toContain("Loading folder history");
  expect(loading).toMatch(/Clean.*Recency unknown/);
  activity = { ...activity, pending: false, folderError: new Error("unavailable") };
  const partial = renderToStaticMarkup(<PipelinesPage />);
  expect(partial).toMatch(/role="alert".*Folder history incomplete.*Refresh/);
  expect(partial).toMatch(/Clean.*Recency unknown/);
  expect(partial).toContain('<i class="neutral">');
  expect(renderToStaticMarkup(<RunsIndex />)).toContain("Clean</span><small>Recency unknown");
  search = { layout: "list" };
  expect(renderToStaticMarkup(<RunsIndex />)).toContain("Clean</span><small>Recency unknown");
  const uncertain = detail(run, selected);
  expect(uncertain.match(/Recency unknown/g)).toHaveLength(2);
  expect(uncertain).toMatch(/Recency unknown.*Clean.*Check finished/);
  expect(uncertain).not.toContain("Latest drift check");

  folders.set("new", [{ ...folder, status: "succeeded", drift_detected: true }]);
  activity = { ...activity, ...indexRuns([newer, run], folders, true) };
  const historical = detail(run, selected);
  expect(historical).toMatch(/Historical check.*Clean.*infra\/a.*Historical.*Clean/);
  expect(historical).not.toMatch(/Recency unknown|Latest drift check/);

  // The selected folder is available only from detail. Registry order breaks the timestamp tie.
  activity = { ...activity, ...indexRuns([newer, run], new Map([["new", selected]]), true) };
  expect(detail(run, selected)).toContain("Historical check");

  activity = indexRuns([newer, run], folders);
  expect(detail(run, selected)).toContain("Latest drift check · Drifted");
  const complete = renderToStaticMarkup(<PipelinesPage />);
  expect(complete).toMatch(/Clean.*Historical/);
  expect(complete).not.toMatch(/Recency unknown|Folder history incomplete/);
});

it("distinguishes the skipped lock from a real attempt in evidence and timeline", () => {
  const locked = { ...folder, execution_id: "skipped-infra/a" };
  const skipped = detail("skipped", [locked]);
  expect(skipped).toContain("Skipped");
  expect(skipped.match(/Folder locked/g)).toHaveLength(2);
  expect(skipped).not.toMatch(/In progress|Attempt/);
  const mixed = detail("skipped", [locked, { ...folder, folder: "infra/b", folder_id: "b", status: "succeeded" }]);
  expect(mixed).toContain("infra/b · Completed");
  expect(mixed.match(/Attempt 1/g)).toHaveLength(1);
  expect(detail("failed", [locked])).toContain("infra/a · Skipped · Folder locked");
  expect(detail("running", [folder])).toContain("infra/a · In progress");
});

it("keeps the configuration error in the run evidence without inventing a folder attempt", () => {
  const html = detail("failed", [{
    ...folder, folder: "config", account_id: "", status: "infrastructure_error",
    execution_id: "config-run", outcome: { error: "configuration resolution failed" },
  }]);
  expect(html).toContain("configuration resolution failed");
  expect(html).not.toContain("Attempt");
});

it("only offers supported outputs and retains the structured checks", () => {
  const record = { ...folder, status: "succeeded", manifest_s3_uri: "s3://tmp/manifest.json",
    checks: [{ kind: "policy", status: "passed", name: "Budget" }] };
  const html = detail("succeeded", [record], ["checks.json", "tf/plan.out", "plan.tfplan", "init.out", "tfsec.json"]);
  expect(html).toContain("policy · passed · Budget");
  expect(html.match(/View output/g)).toHaveLength(2);
  for (const block of html.split("<details>").slice(1)) {
    expect(block.includes("View output")).toBe(/init\.out|tfsec\.json/.test(block));
  }
});

function driftIndex(filters: RunsSearch) {
  const mixed: RunRecord = {
    run_id: "mixed", repo_name: "org/alpha", trigger_id: "alpha", action: "drift",
    commit_hash: "a".repeat(40), status: "skipped", created_at: 2, updated_at: 2, expire_ttl: 300,
  };
  const failed = { ...mixed, run_id: "failed-id", repo_name: "org/ops", trigger_id: "ops", status: "failed" };
  const cache = {
    ...folder, folder: "infra/cache", folder_id: "aW5mcmEvY2FjaGU", status: "succeeded", drift_detected: true,
  };
  const queue = {
    ...folder, folder: "infra/queue", folder_id: "aW5mcmEvcXVldWU", account_id: "210987654321",
    execution_id: "skipped-infra/queue",
  };
  const config = {
    ...folder, folder: "config", account_id: "", status: "infrastructure_error", execution_id: "config-failed-id",
  };
  activity = indexRuns([mixed, failed], new Map<string, FolderRecord[]>([
    ["mixed", [cache, queue]], ["failed-id", [config]],
  ]));
  search = { view: "drift", ...filters };
  return renderToStaticMarkup(<RunsIndex />);
}

it("filters and links each verified folder while keeping the skipped run inconclusive", () => {
  const completed = driftIndex({ execution: "Completed" });
  expect(completed).toContain("1 target");
  expect(completed).toContain("infra/cache · Drifted · Completed");
  expect(completed).toMatch(/title="Latest drift check · [^"]+ · Drifted · Completed"/);
  expect(completed.match(/hash="folder-123456789012-aW5mcmEvY2FjaGU"/g)).toHaveLength(2);
  expect(completed).not.toMatch(/infra\/queue|Folder unavailable/);
  expect(activity.rows[0]).toMatchObject({ execution: "Skipped", result: "Unknown" });
  const evidence = detail("skipped", activity.rows[0].folders);
  expect(evidence).toContain('id="folder-123456789012-aW5mcmEvY2FjaGU" tabindex="-1">infra/cache');
  expect(evidence).toContain('id="folder-210987654321-aW5mcmEvcXVldWU" tabindex="-1">infra/queue');
  const skipped = driftIndex({ execution: "Skipped" });
  expect(skipped).toContain("infra/queue · Unknown · Skipped");
  expect(skipped).not.toContain("infra/cache");
});

it("filters unresolved drift links without counting them as targets", () => {
  expect(driftIndex({})).toContain("org/ops · failed-id · Failed · Folder unavailable");
  expect(driftIndex({ q: "failed-id" })).toContain("Folder unavailable");
  expect(driftIndex({ execution: "Failed" })).toContain("0 targets");
  expect(driftIndex({ repository: "org/alpha" })).not.toContain("Folder unavailable");
  expect(driftIndex({ q: "infra/cache" })).not.toContain("Folder unavailable");
});

it("retains active selections after polling or a reload removes their last loaded match", () => {
  const html = driftIndex({ view: undefined, layout: "list", repository: "org/archive", execution: "In progress" });
  expect(html).toContain('<option selected="">org/archive</option>');
  expect(html).toContain('<option selected="">In progress</option>');
  expect(html).toContain("No matching runs");
});

describe("unmerged apply warning", () => {
  const earlier = {
    pr_number: 12, applied_at: 1_786_352_460, checked_at: 1_786_360_000, pr_state: "open" as const,
    title: "Add <b>job</b> queue", author: "sample-author",
  };
  const warned = (extra: Partial<FolderRecord> = {}) => ({
    ...folder, status: "succeeded", plan_counts: { add: 1, change: 0, destroy: 2 }, unmerged_apply: earlier, ...extra,
  });

  it("links the earlier pull request and names its author, date and deletions", () => {
    const html = detail("succeeded", [warned()]);
    expect(html).toContain('href="https://github.com/org/repo/pull/12"');
    expect(html).toContain("PR #12");
    expect(html).toContain("PR author sample-author");
    expect(html).toContain("10 Aug 2026");
    expect(html).toContain("open and not merged when this run finished");
    expect(html).toContain("2 to destroy, replacements included");
    expect(html).toContain("not necessarily the person who applied");
    expect(html).toContain("&lt;b&gt;job&lt;/b&gt;");
    expect(html).not.toContain("<b>job</b>");
  });

  it("does not claim an unchecked pull request is unmerged, and needs no title or counts", () => {
    const html = detail("succeeded", [warned({
      plan_counts: undefined,
      unmerged_apply: { pr_number: 12, applied_at: 1, checked_at: 2, pr_state: "unknown" },
    })]);
    expect(html).toContain("merge status could not be checked");
    expect(html).not.toContain("not merged");
    expect(html).not.toContain("PR author sample");
    expect(html).not.toContain("The plan counts");
  });

  it.each([
    ["plan", false], ["report", false], ["drift", false], ["plan_destroy", true], ["destroy", true],
  ])("gives advice that fits a %s run", (action, destroys) => {
    const html = detail({
      run_id: "run", repo_name: "org/repo", trigger_id: "prod", action: action as RunRecord["action"],
      commit_hash: "a".repeat(40), status: "succeeded", created_at: 1, updated_at: 2, expire_ttl: 300,
    }, [warned()]);
    for (const advice of [
      "If confirmed, a destroy can remove resources from the earlier pull request, even after that pull request is merged.",
      "Review the planned deletions. Do not confirm the destroy if those resources should stay.",
    ]) expect(html.includes(advice)).toBe(destroys);
    for (const advice of [
      "If this branch lacks those changes, this plan can remove or revert them.",
      "If its changes should stay, merge them, update this branch and plan again.",
    ]) expect(html.includes(advice)).toBe(!destroys);
    expect(html).toContain('href="https://github.com/org/repo/pull/12"');
    expect(html).toContain("PR author sample-author");
    expect(html).toContain("open and not merged when this run finished");
    expect(html).toContain("2 to destroy, replacements included");
  });

  it("stays on the affected folder and is absent without the field", () => {
    const other = { ...folder, folder: "infra/b", folder_id: "aW5mcmEvYg", status: "succeeded" };
    const headline = "Another pull request applied to this Terraform state";
    expect(detail("succeeded", [warned(), other]).split(headline)).toHaveLength(2);
    expect(detail("succeeded", [other])).not.toContain(headline);
  });
});
