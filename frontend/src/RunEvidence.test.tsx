// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it, vi } from "vitest";
import { RunDetail, runManifestQueryOptions, runRegistryDetailQueryOptions } from "./RunDetail";
import type { FolderRecord, RunRecord } from "./types";

vi.mock("@tanstack/react-router", () => ({
  useParams: () => ({ runId: "run" }),
  useSearch: () => ({}),
  Link: "a",
}));
vi.mock("./registry", async (load) => ({
  ...await load<typeof import("./registry")>(),
  useActivity: () => ({ histories: new Map(), rows: [], query: {} }),
}));

const folder: FolderRecord = {
  folder: "infra/a", folder_id: "aW5mcmEvYQ", account_id: "123456789012",
  execution_id: "run.a.0", attempt: 0, status: "in_progress", updated_at: 2, expire_ttl: 300,
};
function detail(status: string, folders: FolderRecord[], names: string[] = []) {
  vi.stubGlobal("navigator", {});
  const run: RunRecord = {
    run_id: "run", repo_name: "org/repo", trigger_id: "prod", action: "plan",
    commit_hash: "a".repeat(40), status, created_at: 1, updated_at: 2, expire_ttl: 300,
  };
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
afterEach(() => vi.unstubAllGlobals());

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
