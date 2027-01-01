// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { readFileSync } from "node:fs";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./api";
import { RunDetail, runRegistryDetailQueryOptions } from "./RunDetail";
import { RunsIndex } from "./RunsIndex";
import { indexRuns, type RunsSearch } from "./registry";
import type { FolderRecord, RunRecord } from "./types";

vi.mock("@tanstack/react-router", () => ({
  useParams: () => ({ runId: "run" }), useSearch: () => search, useNavigate: () => vi.fn(), useLocation: () => "", Link: "a",
}));
vi.mock("./registry", async (load) => ({
  ...await load<typeof import("./registry")>(),
  useActivity: () => ({ ...activity, query: {}, mutationsListed }),
}));
let search: RunsSearch = {};
let activity = indexRuns([], new Map());
let mutationsListed: boolean | undefined = true;
afterEach(() => {
  search = {};
  activity = indexRuns([], new Map());
  mutationsListed = true;
  vi.unstubAllGlobals();
});

const run = (over: Partial<RunRecord> = {}): RunRecord => ({
  run_id: "run", repo_name: "org/repo", trigger_id: "prod", action: "apply", phase: "confirmation", commit_hash: "a".repeat(40),
  status: "succeeded", created_at: 1, updated_at: 2, expire_ttl: 300, requested_by: "sample-a", confirmed_by: "sample-b",
  notification_target: { type: "github_pr", pr_number: 7 }, ...over,
});
const request = (over: Partial<RunRecord> = {}) => run({ phase: "request", confirmed_by: undefined, ...over });
const folder = (over: Partial<FolderRecord> = {}): FolderRecord => ({
  folder: "infra/a", folder_id: "aW5mcmEvYQ", account_id: "123456789012", execution_id: "run.a.0", attempt: 0,
  status: "succeeded", updated_at: 2, expire_ttl: 300, ...over,
});
const applied = (add: number, change: number, destroy: number) => folder({
  apply_result: { totals: { add, change, destroy }, operations: [{ address: "aws_a.one", action: "create", status: "completed" }] },
});
function detail(record: RunRecord, folders: FolderRecord[]) {
  vi.stubGlobal("navigator", {});
  const client = new QueryClient();
  client.setQueryData(runRegistryDetailQueryOptions("run").queryKey, { run: record, folders });
  const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
  client.clear();
  return html;
}
// The map is the default on a desktop and on a phone. The list is the other layout.
const layouts = (record: RunRecord, folders: FolderRecord[]) => {
  activity = indexRuns([record], new Map([[record.run_id, folders]]));
  return [undefined, "list" as const].map((layout) => {
    search = { layout };
    return renderToStaticMarkup(<RunsIndex />);
  });
};

describe("a request", () => {
  it.each(["apply", "destroy"] as const)("is never shown as a finished %s", (action) => {
    const pages = [...layouts(request({ action }), []), detail(request({ action }), [])];
    for (const html of pages) {
      expect(html).toContain(action === "apply" ? "Apply request" : "Destroy request");
      expect(html).toContain("Confirmation requested");
      // The filter form lists the stored states. Nothing outside it may call a request completed.
      expect(html.replace(/<form.*?<\/form>/s, "")).not.toMatch(/Apply finished|Destroy finished|may have changed|Confirmed by|Completed/);
    }
    expect(pages[2]).toContain("This request changed nothing");
    expect(pages[2]).toContain("A request starts no folder.");
    expect(pages[0]).toContain("No change made");
  });
  it("stays a request when it stopped", () => {
    const html = detail(request({ status: "failed" }), []);
    expect(html).toContain("Request stopped");
    expect(html).toContain("This request changed nothing");
  });
});

describe("a confirmed run", () => {
  it("names who asked, who confirmed and what was recorded", () => {
    const html = detail(run(), [applied(1, 0, 2)]);
    expect(html).toMatch(/Requested by<\/dt><dd>sample-a.*Confirmed by<\/dt><dd>sample-b/);
    expect(html).toContain("Recorded 1 added, 0 changed, 2 destroyed.");
    expect(html).toContain("1 added, 0 changed, 2 destroyed</span>");
    expect(html).toContain("aws_a.one");
    expect(html).toContain("https://github.com/org/repo/pull/7");
    expect(html).not.toMatch(/to add|to destroy/);
    for (const page of layouts(run(), [applied(1, 0, 2)])) expect(page).toContain("1 added, 0 changed, 2 destroyed");
  });
  it("tells a recorded zero from no result", () => {
    for (const html of layouts(run(), [applied(0, 0, 0)])) expect(html).toContain("No changes");
    for (const html of layouts(run(), [folder()])) {
      expect(html).toContain("No totals recorded");
      expect(html).not.toContain("No changes");
    }
    for (const html of layouts(run(), [applied(1, 0, 0), folder({ folder: "infra/b", folder_id: "b" })]))
      expect(html).toContain("1 of 2 folders");
    expect(detail(run(), [folder()])).toContain("the outcome is unknown");
  });
  it.each(["succeeded", "failed"])("does not say that nothing changed when no folder was recorded (%s)", (status) => {
    const html = detail(run({ status }), []);
    expect(html).toContain("No folder result was recorded");
    expect(html).toContain("That does not prove that nothing changed.");
    expect(html).toContain("Confirmation posted by");
    expect(html).not.toMatch(/Apply finished|Confirmed by|No folder ran/);
  });
  it("says that a locked folder was not started", () => {
    const locked = folder({ status: "in_progress", execution_id: "skipped-infra/a" });
    const html = detail(run({ status: "skipped" }), [locked]);
    expect(html).toContain("Not started");
    expect(html).not.toContain("may have changed");
    expect(detail(run({ status: "failed" }), [locked, folder({ folder: "b", folder_id: "b", status: "failed" })]))
      .toContain("Resources may have changed");
    expect(detail(run({ status: "skipped", folder_count: 2 }), [locked])).toContain("Resources may have changed");
  });
  describe.each(["apply", "destroy"] as const)("that stopped (%s)", (action) => {
    const busy = { stage: "resolve", summary: "another run holds folder 'infra/a', so nothing was started" };
    const config = folder({
      folder: "config", folder_id: "Y29uZmln", account_id: "", status: "infrastructure_error", execution_id: "skipped-config",
      outcome: { error: busy.summary },
    });
    const stopped = run({ action, status: "failed", folder_count: 1, failure: busy });
    it("agrees with its banner when no folder was started", () => {
      // A caller with limited access receives the same run row and the same reason.
      for (const folders of [[config], []])
        for (const record of [stopped, { ...stopped, status: "running" }, { ...stopped, phase: undefined }]) {
          const html = detail(record, folders);
          expect(html).toContain("Stopped at resolve: another run holds folder");
          expect(html).toContain('<p class="lead">Not started</p><p>No folder was started.</p>');
          expect(html).toContain("This run stopped before it started a folder, so it changed nothing.");
          expect(html).not.toMatch(/does not prove|No folder result was recorded|may have changed|may be changing|not known|0 of 1/);
        }
    });
    it("stays uncertain without that proof", () => {
      const unknown = [
        detail({ ...stopped, failure: undefined }, [config]),
        detail({ ...stopped, failure: { stage: "apply", summary: "sample" } }, []),
      ];
      for (const html of unknown) {
        expect(html).toContain("That does not prove that nothing changed.");
        expect(html).not.toMatch(/changed nothing|Not started|No folder was started/);
      }
      const reached = detail(stopped, [folder({ status: "failed" })]);
      expect(reached).toContain("Resources may have changed");
      expect(reached).not.toMatch(/changed nothing|No folder was started/);
    });
  });
  it("keeps running and failed runs uncertain", () => {
    expect(detail(run({ status: "running" }), [folder({ status: "in_progress" })])).toContain("Resources may be changing");
    expect(layouts(run({ status: "running" }), [])[0]).toContain("No result yet");
    expect(detail(run({ status: "failed" }), [folder({ status: "failed" })])).toContain("Resources may have changed");
  });
});

it("does not guess when the record shows neither a request nor a confirmation", () => {
  const html = detail(run({ phase: undefined, confirmed_by: undefined }), []);
  expect(html).toContain("Result not known");
  expect(html).not.toMatch(/Apply finished|changed nothing/);
});

describe("limited access", () => {
  it("says that names are withheld and keeps the totals", () => {
    const html = detail(run(), [folder({ apply_result: { totals: { add: 1, change: 0, destroy: 0 } } })]);
    expect(html).toContain("Your access does not include the resource names.");
    expect(html).toContain("Recorded 1 added");
    expect(detail(run(), [applied(1, 0, 0)])).not.toContain("does not include the resource names");
  });
  it("never counts hidden runs as zero", () => {
    expect(layouts(run(), [])[0]).toContain("Apply and destroy<span>1</span>");
    mutationsListed = false;
    for (const html of layouts(run({ action: "plan", phase: undefined }), [])) {
      expect(html).toContain("Your access does not include their history.");
      expect(html).not.toContain("Apply and destroy<span>");
    }
    mutationsListed = undefined;
    expect(layouts(run(), [])[0]).not.toMatch(/are not listed here|Apply and destroy<span>/);
  });
  it("explains a refused run", async () => {
    vi.stubGlobal("navigator", {});
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false } } });
    await client.prefetchQuery({
      ...runRegistryDetailQueryOptions("run"), queryFn: () => Promise.reject(new ApiError(403, "caller is not authorized")),
    });
    const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
    client.clear();
    expect(html).toContain("Your access does not include this run.");
  });
});

it("offers no way to start, confirm or open a plan from an apply or destroy", () => {
  for (const action of ["apply", "destroy"] as const)
    for (const record of [run({ action }), request({ action })]) {
      const html = detail(record, record.phase === "request" ? [] : [applied(1, 0, 0)]);
      const buttons = [...html.matchAll(/<button[^>]*>(.*?)<\/button>/g)].map((match) => match[1]);
      expect(buttons.join(" ")).not.toMatch(/apply|destroy|confirm|plan/i);
      expect(html).not.toMatch(/<form|<input|tf (apply|destroy) confirm|Plan text|plan\.tfplan/);
    }
});

it("keeps the phone layout rules that the history uses", () => {
  const css = (name: string) => readFileSync(new URL(`./styles/${name}.css`, import.meta.url), "utf8");
  const phone = (text: string) => text.slice(text.indexOf("@media(max-width:760px){\n"));
  expect(phone(css("detail"))).toContain(".overview{grid-template-columns:minmax(0,1fr)}");
  expect(phone(css("detail"))).toContain(".change:not(button) code{flex-basis:100%}");
  expect(css("runs")).toContain('grid-template-areas:"name name name" "meta meta meta" "status result info"');
});
