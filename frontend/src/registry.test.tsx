// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi, afterEach } from "vitest";
import { Source, Result } from "./Activity";
import { checksForSelection, finding, indexRuns, execution } from "./registry";
import { getRunRegistryDetail, listRuns, listFolders, readArtifact, serverNow } from "./api";
import type { RunRecord, FolderRecord } from "./types";

const run: RunRecord = {
  run_id: "check",
  repo_name: "org/network",
  trigger_id: "prod",
  action: "drift",
  commit_hash: "a".repeat(40),
  status: "succeeded",
  drift_detected: false,
  created_at: 1,
  updated_at: 2,
  expire_ttl: 300,
  notification_target: { type: "github_pr", pr_number: 482 },
};
const folder: FolderRecord = {
  run_id: run.run_id,
  folder: "infra/app",
  folder_id: "aW5mcmEvYXBw",
  account_id: "123456789012",
  execution_id: "check.app.0",
  attempt: 0,
  status: "succeeded",
  updated_at: 2,
  expire_ttl: 300,
  drift_detected: false,
};

describe("drift evidence", () => {
  it.each(["failed", "infrastructure_error", "accepted", "running", "in_progress", "skipped", "unrecognized"])(
    "requires successful execution even with a filed boolean (%s)",
    (status) => {
      for (const drift_detected of [true, false]) {
        expect(finding({ ...run, status, drift_detected })).toBe("Unknown");
        expect(finding(run, { ...folder, status, drift_detected })).toBe("Unknown");
      }
      expect(execution({ status })).not.toBe("Completed");
    },
  );
  it.each([
    ["failed", "Drifted", "Clean"],
    ["infrastructure_error", "Drifted", "Clean"],
    ["skipped", "Drifted", "Clean"],
    ["accepted", "Unknown", "Unknown"],
    ["running", "Unknown", "Unknown"],
    ["unrecognized", "Unknown", "Unknown"],
  ])("reads a succeeded folder on its own once the run has ended (%s)", (status, drifted, clean) => {
    expect(finding({ ...run, status }, { ...folder, drift_detected: true })).toBe(drifted);
    expect(finding({ ...run, status }, folder)).toBe(clean);
    expect(finding({ ...run, status }, { ...folder, drift_detected: undefined })).toBe("Unknown");
  });
  it("does not substitute the run aggregate for missing folder evidence", () => {
    expect(finding(run, { ...folder, drift_detected: undefined })).toBe("Unknown");
    expect(finding({ ...run, action: "plan" })).toBeUndefined();
  });
  it("includes a bookmarked older check without making it the latest or changing the page", () => {
    const recent = { ...run, run_id: "new", created_at: 5 };
    const { latest } = indexRuns([recent], new Map([["new", [folder]]]));
    const selected = checksForSelection(latest[0].checks, run, folder);
    expect(selected?.map((row) => [row.run.run_id, row.historical])).toEqual([
      ["new", false],
      ["check", true],
    ]);
    expect(latest[0].checks).toHaveLength(1);
  });
  it("keeps the latest check independent of the latest plan, display order, account and trigger", () => {
    const newer = { ...run, run_id: "failed", status: "failed", created_at: 3 };
    const head = [{ ...run, run_id: "plan", action: "plan" as const, created_at: 4 }, newer];
    const older = [run, { ...run, run_id: "another-trigger", trigger_id: "other" }];
    const folders = new Map<string, FolderRecord[]>(
      [...head, ...older].map((r) => [r.run_id, [{ ...folder, run_id: r.run_id }]]),
    );
    folders.get("failed")![0].status = "failed";
    folders.get(run.run_id)!.push({ ...folder, account_id: "210987654321" });
    const { rows, latest } = indexRuns([...head, ...older], folders);
    rows.reverse();
    expect(latest.map((row) => row.result)).toEqual(["Unknown", "Clean", "Clean"]);
    const checks = latest[0].checks!;
    expect(checks.map((r) => r.run.run_id)).toEqual(["failed", "check"]);
    expect(renderToStaticMarkup(<Result row={checks[1]} />)).toContain("Historical");
    expect(renderToStaticMarkup(<Result row={latest[0]} />)).not.toContain("Clean");
  });
});

describe("GitHub source", () => {
  it("links only an explicit GitHub PR on a repository path", () => {
    expect(renderToStaticMarkup(<Source run={run} />)).toContain('href="https://github.com/org/network/pull/482"');
    for (const invalid of [
      { repo_name: "org/../evil" },
      { repo_name: 'org/"><script>' },
      { notification_target: { type: "registry", pr_number: 482 } },
      { notification_target: { type: "github_pr", pr_number: -1 } },
    ]) {
      expect(renderToStaticMarkup(<Source run={{ ...run, ...invalid }} />)).toBe("");
    }
  });
});

describe("registry HTTP boundary", () => {
  afterEach(() => vi.unstubAllGlobals());
  it.each([
    { payload: { results: [] } },
    { payload: [{ result: "ok" }] },
    { payload: { __openciTfClockOffsetMs: "file data", _openciTfClockOffsetMs: 42 } },
  ])("preserves artifact JSON with a server Date header: $payload", async ({ payload }) => {
    vi.stubGlobal("sessionStorage", { getItem: () => "unit-token" });
    vi.stubGlobal("fetch", async () => Response.json(payload, { headers: { Date: new Date().toUTCString() } }));

    const artifact = await readArtifact(run.run_id, folder.folder_id, "tfsec.json");
    expect(artifact).toStrictEqual(payload);
    expect(Object.getOwnPropertyNames(artifact)).toEqual(Object.getOwnPropertyNames(payload));
  });

  it("uses server time for registry and artifact expiry", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => "unit-token" });
    const server = Date.parse("2026-12-29T12:00:00Z");
    const client = server + 60_000;
    const headers = { Date: new Date(server).toUTCString() };
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(Response.json({ runs: [run] }, { headers }))
      .mockResolvedValueOnce(Response.json(run, { headers }))
      .mockResolvedValueOnce(Response.json({ folders: [folder] })));

    const clock = vi.spyOn(Date, "now").mockReturnValue(client);
    try {
      expect(serverNow(await listRuns("", ""), client)).toBe(server);
      expect((await getRunRegistryDetail(run.run_id)).clockOffsetMs).toBe(server - client);
    } finally {
      clock.mockRestore();
    }
  });

  it("retains opaque cursors, repo and trigger scope, and uses authenticated reads for artifact names", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => "unit-token" });
    const requests: string[] = [];
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      expect(new Headers(init.headers).get("authorization")).toBe("Bearer unit-token");
      requests.push(url);
      return Response.json({});
    });
    await listRuns("prod", "org/net", "a+b/c");
    await listFolders("check", new AbortController().signal);
    await readArtifact(run.run_id, folder.folder_id, "tf/plan.out");
    expect(requests[0]).toContain("&trigger_id=prod&repo=org%2Fnet&cursor=a%2Bb%2Fc");
    expect(requests.slice(1)).toEqual([
      "/api/runs/check/folders",
      "/api/runs/check/folders/aW5mcmEvYXBw/artifacts?name=tf%2Fplan.out",
    ]);
  });
});

describe("registry writer records", () => {
  it("keeps configuration failure on the run without adding a drift target named config", () => {
    const failed = { ...run, run_id: "failed", status: "failed" };
    const placeholder = {
      ...folder, folder: "config", account_id: "", status: "infrastructure_error",
      execution_id: "config-failed", outcome: { error: "configuration resolution failed" },
    };
    const real = { ...folder, folder: "config" };
    const index = indexRuns([failed, run], new Map([["failed", [placeholder]], [run.run_id, [real]]]));
    expect(index.latest.map((row) => row.folders)).toEqual([[real]]);
    expect(index.rows[0].run).toBe(failed);
    expect(index.unresolved.map((row) => row.run)).toEqual([failed]);
  });
});
