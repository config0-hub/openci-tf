// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DriftCount } from "./AppShell";
import { RunDetail, runRegistryDetailQueryOptions } from "./RunDetail";
import { RunsIndex } from "./RunsIndex";
import { needsAttention } from "./RunMap";
import { indexRuns, type RunsSearch } from "./registry";
import type { FolderRecord, RunRecord } from "./types";

vi.mock("@tanstack/react-router", async (load) => ({
  ...await load<typeof import("@tanstack/react-router")>(),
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
let activity = indexRuns([], new Map());
afterEach(() => {
  search = {};
  activity = indexRuns([], new Map());
  vi.unstubAllGlobals();
});

// Shaped like GET /runs, which sends no folder total.
const run = (run_id: string, over: Partial<RunRecord> = {}): RunRecord => ({
  run_id, repo_name: "org/repo", trigger_id: "tr-9f3c2e", action: "drift", commit_hash: "a".repeat(40),
  status: "succeeded", created_at: 1, updated_at: 2, expire_ttl: 300, ...over,
});
const folder = (name: string, over: Partial<FolderRecord> = {}): FolderRecord => ({
  folder: name, folder_id: Buffer.from(name).toString("base64url"), account_id: "123456789012",
  execution_id: "x." + name, attempt: 0, status: "succeeded", step_index: 1, updated_at: 2, expire_ttl: 300, ...over,
});
const clean = (name: string) => folder(name, { drift_detected: false });
const drifted = (name: string) => folder(name, { drift_detected: true });
const attention = (index: ReturnType<typeof indexRuns>) => index.rows.filter(needsAttention).map((r) => r.run.run_id);
const map = () => renderToStaticMarkup(<RunsIndex />);

const mixed = run("mixed", { drift_detected: true });
const recheck = run("recheck", { drift_detected: false, created_at: 2 });

describe("needs attention", () => {
  it("clears drift once only the drifted folder is rechecked clean", () => {
    activity = indexRuns([recheck, mixed], new Map([
      ["recheck", [clean("infra/a")]], ["mixed", [drifted("infra/a"), clean("infra/b")]],
    ]));
    expect(attention(activity)).toEqual([]);
    // The original evidence stays, with a note that it no longer describes the target.
    expect(map()).toContain("0 need attention");
    expect(map()).toContain("Drift found</span><small>Newer check exists</small>");
    expect(activity.rows[1].result).toBe("Drifted");
    expect(activity.histories.get(activity.latest[0].key)?.map((c) => c.result)).toEqual(["Clean", "Drifted"]);
  });

  it("keeps drift that no later check covers", () => {
    const newer = new Map([["recheck", [clean("infra/a")]], ["mixed", [drifted("infra/a"), drifted("infra/b")]]]);
    expect(attention(indexRuns([recheck, mixed], newer))).toEqual(["mixed"]);
    // The same folder in another account or trigger is another target.
    for (const [head, record] of [
      [recheck, { ...clean("infra/a"), account_id: "210987654321" }],
      [{ ...recheck, trigger_id: "other" }, clean("infra/a")],
      [{ ...recheck, repo_name: "org/other" }, clean("infra/a")],
      [{ ...recheck, action: "plan" as const }, folder("infra/a")],
    ] as const) {
      const index = indexRuns([head, mixed], new Map([[head.run_id, [record]], ["mixed", [drifted("infra/a")]]]));
      expect(attention(index)).toEqual(["mixed"]);
    }
  });

  it.each([
    ["failed", "failed", ["recheck"]],
    ["skipped", "in_progress", ["recheck"]],
    ["running", "in_progress", ["recheck"]],
    ["succeeded", "succeeded", ["recheck"]],
  ])("moves attention to an inconclusive newer check (%s)", (status, folderStatus, expected) => {
    const head = run("recheck", { status, created_at: 2 });
    const index = indexRuns([head, mixed], new Map([
      ["recheck", [folder("infra/a", { status: folderStatus })]],
      ["mixed", [drifted("infra/a"), clean("infra/b")]],
    ]));
    expect(attention(index)).toEqual(expected);
    expect(index.latest.map((r) => r.result)).toEqual(["Unknown", "Clean"]);
    activity = index;
    // A skipped or unfinished check exists, but it did not recheck anything.
    expect(map()).toContain("Drift found</span><small>Newer check exists</small>");
  });

  it("clears nothing on missing evidence", () => {
    const only = new Map([["mixed", [drifted("infra/a"), clean("infra/b")]]]);
    // The newer run is known, its folders are not.
    expect(attention(indexRuns([recheck, mixed], only, true))).toEqual(["mixed"]);
    // A page that starts at an older cursor has no newer check.
    expect(attention(indexRuns([mixed], only, true))).toEqual(["mixed"]);
    expect(attention(indexRuns([mixed], new Map(), true))).toEqual(["mixed"]);
    // The run reports drift that its loaded folders do not explain.
    expect(attention(indexRuns([recheck, mixed], new Map([
      ["recheck", [clean("infra/a")]], ["mixed", [folder("infra/a"), clean("infra/b")]],
    ])))).toEqual(["mixed"]);
  });

  it("keeps a failed run after a clean recheck", () => {
    const failed = run("mixed", { status: "failed", drift_detected: true });
    expect(attention(indexRuns([recheck, failed], new Map([
      ["recheck", [clean("infra/a")]], ["mixed", [drifted("infra/a")]],
    ])))).toEqual(["mixed"]);
  });
});

describe("a failed folder beside verified folders", () => {
  const failed = folder("infra/c", { status: "failed" });
  const partial = run("run", { status: "failed", drift_detected: true });
  const folders = [drifted("infra/a"), clean("infra/b"), failed];
  const after = (...checked: FolderRecord[]) =>
    indexRuns([recheck, partial], new Map([["recheck", checked], ["run", folders]]));

  it("keeps each verified result while the run stays failed and unknown", () => {
    activity = indexRuns([partial], new Map([["run", folders]]));
    expect(activity.latest.map((row) => row.result)).toEqual(["Drifted", "Clean", "Unknown"]);
    expect(activity.rows[0]).toMatchObject({ result: "Unknown", execution: "Failed" });
    expect(attention(activity)).toEqual(["run"]);
    expect(renderToStaticMarkup(<DriftCount latest={activity.latest} more={false} />))
      .toContain("1 drifted target in loaded checks, 1 unknown.");
    vi.stubGlobal("navigator", {});
    const client = new QueryClient();
    client.setQueryData(runRegistryDetailQueryOptions("run").queryKey, { run: partial, folders });
    const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
    client.clear();
    const [verdict, ...evidence] = html.replace(/<aside>.*/, "").split("<article");
    expect(verdict).toMatch(/Drift unknown.*Check failed/);
    expect(evidence[0]).toMatch(/infra\/a.*Drift found.*Check finished/);
    expect(evidence[1]).toMatch(/infra\/b.*Clean.*Check finished/);
    expect(evidence[2]).toMatch(/infra\/c.*Drift unknown.*Check failed/);
  });

  it("follows recency per folder and never clears the failed run", () => {
    activity = after(clean("infra/a"));
    expect(activity.latest.map((row) => row.result)).toEqual(["Clean", "Clean", "Unknown"]);
    expect(activity.rows[1].rechecked).toBe(false);
    activity = after(clean("infra/a"), clean("infra/c"));
    expect(activity.rows[1]).toMatchObject({ rechecked: true, historical: false });
    expect(attention(activity)).toEqual(["run"]);
  });

  it("lets a verified folder of a newer failed run replace its older result", () => {
    const head = { ...partial, run_id: "newer", created_at: 3 };
    activity = indexRuns([head, mixed], new Map([
      ["newer", [clean("infra/a"), failed]], ["mixed", [drifted("infra/a"), clean("infra/c")]],
    ]));
    expect(activity.latest.map((row) => row.result)).toEqual(["Clean", "Unknown"]);
    expect(attention(activity)).toEqual(["newer"]);
  });
});

describe("execution and finding words", () => {
  it("separates a finished check from its drift finding on the map and keeps list columns", () => {
    activity = indexRuns([mixed], new Map([["mixed", [drifted("infra/a")]]]));
    expect(map()).toContain("Check finished");
    expect(map()).toContain("Drift found");
    search = { layout: "list" };
    expect(map()).toMatch(/Drifted<\/span>.*Completed<\/span>/);
    expect(map()).not.toMatch(/Check finished|Drift found/);
  });
  it("leaves plan execution words alone", () => {
    activity = indexRuns([run("p", { action: "plan" })], new Map([["p", [folder("infra/a")]]]));
    expect(map()).toContain("Completed");
    expect(map()).not.toContain("Check finished");
  });
});

describe("plan totals", () => {
  const plan = (over: Partial<RunRecord>, ...folders: FolderRecord[]) => {
    activity = indexRuns([run("p", { action: "plan", ...over })], new Map([["p", folders]]));
    const layouts = [undefined, "list" as const].map((layout) => {
      search = { layout };
      return map();
    });
    return layouts;
  };
  const counts = (add: number, change: number, destroy: number) => ({ plan_counts: { add, change, destroy } });
  it("sums every folder in both layouts", () => {
    for (const html of plan({}, folder("a", counts(2, 0, 1)), folder("b", counts(1, 4, 0)))) {
      expect(html).toContain("3 to add, 4 to change, 1 to destroy");
      expect(html).not.toMatch(/of 2 folders|so far/);
    }
  });
  it("shows a known zero and never invents one", () => {
    for (const html of plan({}, folder("a", counts(0, 0, 0)))) expect(html).toContain("No changes");
    for (const html of plan({}, folder("a"), folder("b"))) {
      expect(html).toContain("2 folders");
      expect(html).not.toMatch(/to add|No changes/);
    }
  });
  it("labels a partial total", () => {
    for (const html of plan({ status: "failed" }, folder("a", counts(0, 0, 0)), folder("b", { status: "failed" }))) {
      expect(html).toMatch(/0 to add, 0 to change, 0 to destroy.*1 of 2 folders/);
    }
    for (const html of plan({ status: "running" }, folder("a", counts(1, 0, 0)))) expect(html).toContain("So far");
  });
});

describe("run names", () => {
  const name = (record: RunRecord, ...folders: FolderRecord[]) =>
    indexRuns([record], new Map([[record.run_id, folders]])).rows[0].target;
  it("names folders and keeps pipelines", () => {
    expect(name(run("r"), folder("infra/a"))).toBe("infra/a");
    expect(name(run("r"), folder("infra/a"), folder("infra/b"), folder("infra/c"))).toBe("infra/a + 2 more");
    expect(name(run("r", { pipeline: "release" }), folder("infra/a"), folder("infra/b"))).toBe("release");
    expect(name(run("r"))).toBe("Trigger tr-9f3c2e");
  });
  it("still finds a run by its trigger", () => {
    activity = indexRuns([run("r")], new Map([["r", [folder("infra/a"), folder("infra/b")]]]));
    search = { q: "tr-9f3c2e" };
    expect(map()).toContain("infra/a + 1 more");
  });
});

describe("drift badge", () => {
  const badge = (runs: RunRecord[], folders: [string, FolderRecord[]][], more = false) =>
    renderToStaticMarkup(<DriftCount latest={indexRuns(runs, new Map(folders)).latest} more={more} />);
  it("counts current drifted targets, not every target", () => {
    const html = badge([recheck, mixed], [
      ["recheck", [clean("infra/a")]], ["mixed", [drifted("infra/a"), drifted("infra/b"), clean("infra/c")]],
    ]);
    expect(html).toContain("1 drifted");
    expect(html).toContain("1 drifted target in loaded checks");
  });
  it("discloses older pages and unknown targets", () => {
    const html = badge([mixed], [["mixed", [drifted("infra/a"), folder("infra/b")]]], true);
    expect(html).toContain("1+ drifted");
    expect(html).toContain("1 unknown. Older checks not loaded.");
  });
});

describe("resource changes in drift detail", () => {
  function detail(over: Partial<RunRecord>, ...folders: FolderRecord[]) {
    vi.stubGlobal("navigator", {});
    const record = run("run", { drift_detected: folders[0].drift_detected, ...over });
    activity = indexRuns([record], new Map([["run", folders]]));
    const client = new QueryClient();
    client.setQueryData(runRegistryDetailQueryOptions("run").queryKey, { run: record, folders });
    const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
    client.clear();
    return html;
  }
  const address = 'module.app["<b>"].aws_s3_bucket.logs';
  it("lists each action and escaped address with the totals", () => {
    const html = detail({}, folder("infra/a", {
      drift_detected: true, plan_counts: { add: 1, change: 1, destroy: 1 },
      resource_changes: [{ address, action: "replace" }, { address: "aws_vpc.main", action: "update" }],
    }));
    expect(html).toContain("Check finished");
    expect(html).toContain("Drift found");
    expect(html).toMatch(/replace.*module\.app\[&quot;&lt;b&gt;&quot;\]\.aws_s3_bucket\.logs.*update.*aws_vpc\.main/);
    expect(html).toContain("1 to add, 1 to change, 1 to destroy");
    expect(html).not.toMatch(/incomplete|unavailable/);
  });
  it("discloses a truncated list", () => {
    expect(detail({}, folder("infra/a", {
      drift_detected: true, resource_changes: [{ address, action: "delete" }], resource_changes_truncated: true,
    }))).toContain("This list is incomplete");
  });
  it("tells an empty list from an older record", () => {
    const none = detail({}, { ...clean("infra/a"), resource_changes: [], plan_counts: { add: 0, change: 0, destroy: 0 } });
    expect(none.match(/No (resource )?changes/g)).toEqual(["No resource changes"]);
    const outputs = detail({}, { ...drifted("infra/a"), resource_changes: [] });
    expect(outputs).toContain("no resource change was recorded");
    for (const older of [clean("infra/a"), drifted("infra/a"), folder("infra/a")]) {
      const html = detail({}, older);
      expect(html).toContain("The resource list is unavailable for this check.");
      expect(html).not.toMatch(/older checks|some roles/i);
      expect(html).not.toContain("No resource changes");
    }
  });
  it("never says no changes beside drift or a listed resource", () => {
    const plan_counts = { add: 0, change: 0, destroy: 0 };
    const read = detail({}, { ...drifted("infra/a"), plan_counts, resource_changes: [{ address: "data.aws_ami.a", action: "read" }] });
    expect(read).toContain("data.aws_ami.a");
    for (const html of [read, detail({}, { ...drifted("infra/a"), plan_counts })]) expect(html).not.toContain("No changes");
  });
  it("treats a finished folder's plan counts as final while the run continues", () => {
    const html = detail({ action: "plan", status: "running" },
      folder("infra/a", { plan_counts: { add: 4, change: 0, destroy: 0 } }), folder("infra/b", { status: "in_progress" }));
    expect(html).toContain("4 to add");
    expect(html).not.toContain("So far");
  });
  it("claims nothing before a result and treats plans like drift checks", () => {
    expect(detail({ status: "running" }, folder("infra/a", { status: "in_progress" }))).not.toMatch(/resource change/i);
    expect(detail({ status: "failed" }, folder("infra/a", { status: "failed" }))).not.toMatch(/resource change/i);
    expect(detail({ action: "plan" }, folder("infra/a"))).toContain("The resource list is unavailable for this check.");
  });
});
