// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { readdirSync, readFileSync } from "node:fs";
import { focusManager, onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { getRunPlan } from "./api";
import { countActions, emptyListNote, fieldValue, keyed, planLine, replacementNote, runRisk, selectChanges } from "./plan";
import { ChangeDetail, PlanText, runPlanQueryOptions, usePlan } from "./PlanEvidence";
import { RunDetail, runManifestQueryOptions, runRegistryDetailQueryOptions } from "./RunDetail";
import { indexRuns } from "./registry";
import { testDom } from "./testDom";
import type { FolderRecord, PlanPage, RunRecord } from "./types";

vi.mock("@tanstack/react-router", () => ({
  useParams: () => ({ runId: "run" }), useSearch: () => ({}), useLocation: () => "", Link: "a",
}));
vi.mock("./registry", async (load) => ({
  ...await load<typeof import("./registry")>(),
  useActivity: () => ({ ...indexRuns([], new Map()), query: {} }),
}));
afterEach(() => {
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const run = (over: Partial<RunRecord> = {}): RunRecord => ({
  run_id: "run", repo_name: "org/repo", trigger_id: "prod", action: "plan", commit_hash: "a".repeat(40),
  status: "succeeded", created_at: 1, updated_at: 2, expire_ttl: 300, ...over,
});
const folder = (over: Partial<FolderRecord> = {}): FolderRecord => ({
  folder: "infra/a", folder_id: "aW5mcmEvYQ", account_id: "123456789012", execution_id: "run.a.0", attempt: 0,
  status: "succeeded", updated_at: 2, expire_ttl: 300, ...over,
});
const counts = (add: number, change: number, destroy: number) => ({ add, change, destroy });

function page(record: RunRecord, folders: FolderRecord[], plan?: PlanPage[], expires = "2099-01-02T00:00:00Z") {
  vi.stubGlobal("navigator", {});
  const client = new QueryClient();
  client.setQueryData(runRegistryDetailQueryOptions("run").queryKey, { run: record, folders, clockOffsetMs: 0 });
  for (const item of folders.filter((f) => f.manifest_s3_uri))
    client.setQueryData(runManifestQueryOptions("run", item).queryKey, {
      execution_id: item.execution_id, action: record.action, generated_at: "2026-08-10T12:00:00Z",
      manifest_s3_uri: item.manifest_s3_uri!, manifest_sha256: "b".repeat(64),
      entries: [{
        name: "tf/plan.out", s3_uri: "s3://tmp/x", content_type: "text/plain", size: 1, checksum: "c".repeat(64), expires_at: expires,
      }],
    });
  if (plan)
    client.setQueryData(runPlanQueryOptions("run", folders[0]).queryKey, { pages: plan, pageParams: plan.map((_, i) => i + 1) });
  const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
  client.clear();
  return html;
}

describe("change list", () => {
  const changes = ["read", "create", "update", "forget", "replace", "delete", "create"]
    .map((action, i) => ({ action, address: `aws_x.${action}_${i}` }));

  it("puts deletions and replacements first and reads last", () => {
    expect(selectChanges(changes, "", false).map((c) => c.action))
      .toEqual(["delete", "replace", "forget", "update", "create", "create", "read"]);
    expect(countActions(changes)[0]).toEqual(["delete", 1]);
    expect(changes[0].action).toBe("read");
  });
  it("searches every word over address and action", () => {
    expect(selectChanges(changes, " CREATE _6 ", false).map((c) => c.address)).toEqual(["aws_x.create_6"]);
    expect(selectChanges(changes, "create", true)).toEqual([]);
  });
  it("never filters out an action it does not know", () => {
    expect(selectChanges([...changes, { action: "explode", address: "a" }], "", true).map((c) => c.action))
      .toEqual(["explode", "delete", "replace"]);
  });
  it("never says there is no deletion when the list or the totals leave room for one", () => {
    expect(emptyListNote(true, false, counts(1, 0, 0))).toBe("No deletions or replacements.");
    expect(emptyListNote(true, true, counts(1, 0, 0))).toContain("the list is incomplete");
    expect(emptyListNote(true, false, counts(1, 0, 1))).toContain("the plan counts 1 to destroy");
    expect(emptyListNote(false, true, undefined)).toBe("No change matches.");
  });
  it("keeps repeated masked addresses apart", () => {
    const same = { address: 'a.b["***"]', action: "delete" };
    expect(new Set(keyed([same, same]).map((c) => c.key)).size).toBe(2);
  });
  it("gives an exact replacement number only for a complete list", () => {
    const one = [{ address: "a", action: "replace" }];
    expect(replacementNote(counts(1, 0, 1), one, true)).toContain("1 replacement counts in both");
    for (const [list, complete] of [[one, false], [undefined, true]] as const)
      expect(replacementNote(counts(1, 0, 1), list, complete)).toContain("not known");
    expect(replacementNote(counts(1, 0, 0), one, true)).toBeUndefined();
  });
});

describe("field values", () => {
  it("never renders a sensitive value, even when one arrives", () => {
    const html = renderToStaticMarkup(<ChangeDetail change={{
      address: "a", action: "update",
      fields: [{ path: "password", change: "update", sensitive: true, before: "old-sample", after: "new-sample" }],
    }} />);
    expect(html).toContain("Sensitive, not shown");
    expect(html).not.toMatch(/old-sample|new-sample/);
  });
  it("separates unknown, multiline, unset and unrecorded values", () => {
    const at = (over: object, side: "before" | "after") => fieldValue({ path: "p", change: "update", ...over }, side);
    expect(at({ unknown_after_apply: true, before: '"a"' }, "after").text).toBe("Known after apply");
    expect(at({ unknown_after_apply: true, before: '"a"' }, "before")).toEqual({ text: '"a"', literal: true });
    expect(at({ multiline: true }, "after").text).toContain("Plan text");
    expect(at({ change: "add" }, "before").text).toBe("Not set");
    expect(at({}, "before").text).toBe("Not recorded");
    expect(at({ before: "" }, "before")).toEqual({ text: "", literal: true });
  });
  it.each([{ sensitive: true }, { multiline: true }, { unknown_after_apply: true }, {}])(
    "never points to an old value of a new field: %o", (kind) => {
      expect(fieldValue({ path: "p", change: "add", ...kind }, "before")).toEqual({ text: "Not set" });
    },
  );
  it("keeps the side that exists apart from the side that does not", () => {
    const text = (over: object, side: "before" | "after") => fieldValue({ path: "p", change: "update", ...over }, side).text;
    expect(text({ change: "add", sensitive: true }, "after")).toBe("Sensitive, not shown");
    expect(text({ change: "add", multiline: true }, "after")).toContain("Plan text");
    expect(text({ change: "add", unknown_after_apply: true }, "after")).toBe("Known after apply");
    for (const kind of [{ sensitive: true }, { multiline: true }, {}]) expect(text({ change: "remove", ...kind }, "after")).toBe("Not set");
    expect(text({ change: "remove", sensitive: true }, "before")).toBe("Sensitive, not shown");
    expect(text({ change: "remove", multiline: true }, "before")).toContain("Plan text");
    for (const side of ["before", "after"] as const) {
      expect(text({ sensitive: true }, side)).toBe("Sensitive, not shown");
      expect(text({ multiline: true }, side)).toContain("Plan text");
      expect(text({}, side)).toBe("Not recorded");
    }
    // An old value that was sent by mistake stays hidden.
    expect(text({ change: "add", sensitive: true, before: "old-sample" }, "before")).toBe("Sensitive, not shown");
  });
  it("gives the recorded reason without a second because", () => {
    const html = renderToStaticMarkup(<ChangeDetail change={{ address: "a", action: "delete", reason: "because key [1] is out of range" }} />);
    expect(html).toContain("Reason in the plan: key [1] is out of range");
  });
  it("explains the recorded replacement order and never guesses one", () => {
    const html = (replace_order?: string) =>
      renderToStaticMarkup(<ChangeDetail change={{ address: "a", action: "replace", replace_order }} />);
    expect(html("delete_then_create")).toContain("old resource is destroyed first");
    expect(html("create_then_delete")).toContain("new resource is created first");
    expect(html()).toContain("did not record which one goes first");
  });
});

describe("plan text", () => {
  const dir = new URL("../../tests/fixtures/plan_text/", import.meta.url);
  it.each(readdirSync(dir))("colors %s by the printed symbols", (name) => {
    const lines = readFileSync(new URL(name, dir), "utf8").split("\n");
    for (const line of lines) {
      const expected = /^\s*(?:-\/\+|\+\/-) /.test(line) ? "k-replace" : /^ <= /.test(line) ? "k-read"
        : /^\s*- /.test(line) ? "k-delete" : /^\s*\+ /.test(line) ? "k-create" : /^\s*~ /.test(line) ? "k-update" : undefined;
      if (expected) expect(planLine(line)).toBe(expected);
      else expect(planLine(line) ?? "k-heading").toBe("k-heading");
    }
  });
  it("prints the text unchanged, escaped and across pages", () => {
    const client = new QueryClient();
    const record = folder();
    client.setQueryData(runPlanQueryOptions("run", record).queryKey, {
      pages: [{ text: '  + a = "<b>"', next_line: 2 }, { text: "Plan: 1 to add, 0 to change, 0 to destroy." }], pageParams: [1, 2],
    });
    const View = () => <PlanText plan={usePlan("run", record, false)} folder={record} expired={false} />;
    vi.stubGlobal("navigator", {});
    const html = renderToStaticMarkup(<QueryClientProvider client={client}><View /></QueryClientProvider>);
    client.clear();
    expect(html).toContain('<span class="k-create">  + a = &quot;&lt;b&gt;&quot;\n</span><span class="k-heading">Plan: 1 to add');
    expect(html).not.toContain("Load more");
  });
  it("asks for one checked page at a time and never for a file", async () => {
    vi.stubGlobal("sessionStorage", { getItem: () => "test-token" });
    const asked: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      asked.push(input);
      return Response.json({ text: "" });
    }));
    await getRunPlan("run/1", "abc", 1);
    await getRunPlan("run/1", "abc", 812);
    expect(asked).toEqual([
      "/api/runs/run%2F1/folders/abc/artifacts?view=plan", "/api/runs/run%2F1/folders/abc/artifacts?view=plan&line=812",
    ]);
  });
});

describe("run risk", () => {
  it("never calls missing or unfinished totals safe", () => {
    const zero = folder({ plan_counts: counts(1, 0, 0) });
    expect(runRisk(run(), [zero])).toMatchObject({ level: "ok", headline: "Nothing to destroy" });
    expect(runRisk(run(), [zero, folder()])).toMatchObject({ level: "warn", detail: "1 of 2 folders has no totals." });
    expect(runRisk(run({ folder_count: 3 }), [zero]).detail).toContain("2 of 3 folders have no totals");
    expect(runRisk(run({ status: "running" }), [zero]).level).toBe("warn");
    expect(runRisk(run(), [folder()])).toMatchObject({ level: "neutral", headline: "Deletions not known" });
    expect(runRisk(run({ action: "drift" }), [folder()]).level).toBe("neutral");
  });
  it("adds up deletions and names the folders", () => {
    const bad = folder({ plan_counts: counts(0, 0, 3) });
    expect(runRisk(run(), [bad, folder()])).toMatchObject({
      level: "bad", headline: "3 to destroy", folders: [bad], detail: expect.stringContaining("1 of 2 folders has no totals"),
    });
  });
  it("splits deletions and replacements the way the pull request does", () => {
    const list = (...actions: string[]) => actions.map((action, i) => ({ action, address: `aws_a.x${i}` }));
    const both = folder({ plan_counts: counts(1, 0, 2), resource_changes: list("delete", "replace", "read") });
    const none = folder({ plan_counts: counts(0, 0, 0) });
    expect(runRisk(run(), [both])).toMatchObject({ level: "bad", headline: "1 to delete, 1 to replace", detail: "" });
    expect(runRisk(run(), [both, both, none]).headline).toBe("2 to delete, 2 to replace");
    expect(runRisk(run({ action: "drift" }), [both])).toMatchObject({
      headline: "1 to delete, 1 to replace", detail: "If the code is applied now.",
    });
    expect(runRisk(run(), [folder({ plan_counts: counts(1, 0, 1), resource_changes: list("replace") })]).headline).toBe("1 to replace");
    // Masked addresses can repeat. Each row still counts.
    const masked = [{ action: "delete", address: 'a.b["***"]' }, { action: "delete", address: 'a.b["***"]' }];
    expect(runRisk(run(), [folder({ plan_counts: counts(0, 0, 2), resource_changes: masked })]).headline).toBe("2 to delete");
    expect(runRisk(run(), [both, folder()]).detail).toBe("1 of 2 folders has no totals.");
  });
  it.each([
    ["no list", {}],
    ["a cut list", { resource_changes: [{ action: "delete", address: "a.b" }, { action: "replace", address: "a.c" }], resource_changes_truncated: true }],
    ["a list that does not fit the totals", { resource_changes: [{ action: "delete", address: "a.b" }] }],
  ])("keeps one destroy total for %s", (_, over) => {
    const unsure = folder({ plan_counts: counts(1, 0, 2), ...over });
    const sure = folder({ plan_counts: counts(0, 0, 1), resource_changes: [{ action: "delete", address: "a.d" }] });
    expect(runRisk(run(), [unsure])).toMatchObject({ headline: "2 to destroy", detail: "Replacements included." });
    expect(runRisk(run(), [sure, unsure]).headline).toBe("3 to destroy");
  });
  it("does not describe a mutation by its plan", () => {
    const planned = folder({ plan_counts: counts(0, 0, 3) });
    for (const action of ["apply", "destroy"] as const) {
      expect(runRisk(run({ action, status: "failed" }), [planned]).headline).toBe("Resources may have changed");
      expect(runRisk(run({ action }), [planned]).detail).toBe("Not every folder recorded totals. See each folder.");
      expect(runRisk(run({ action }), [{ ...planned, apply_result: { totals: counts(0, 0, 0) } }]).detail)
        .toBe("Recorded 0 added, 0 changed, 0 destroyed.");
    }
  });
});

describe("run page", () => {
  const filed = { manifest_s3_uri: "s3://tmp/manifest.json", manifest_sha256: "b".repeat(64) };
  const list = {
    plan_counts: counts(1, 0, 2),
    resource_changes: [{ address: "aws_a.new", action: "create" }, { address: "aws_a.old", action: "delete" }],
  };

  it.each(["plan", "report", "drift", "plan_destroy"] as const)("lists the changes of a %s run, deletions first", (action) => {
    const html = page(run({ action }), [folder({ ...list, ...filed })]);
    expect(html).toMatch(/Outcome.*Target.*Risk.*2 to destroy.*<article.*aws_a\.old.*aws_a\.new.*<aside>.*Run details.*Timeline/s);
    expect(html).toContain("Deletions and replacements only");
    expect(html).toContain("2 of 2 shown");
  });
  it("keeps the whole count beside an incomplete list", () => {
    const html = page(run(), [folder({ ...list, resource_changes_truncated: true })]);
    expect(html).toContain("This list is incomplete. At least one resource is not shown. The plan counts 2 to destroy");
    expect(html).toContain("2 of 2 listed");
    const detailed = page(run(), [folder({ ...list, ...filed })], [{ text: "", changes: list.resource_changes, changes_omitted: 7 }]);
    expect(detailed).toContain("7 more resources are not shown.");
  });
  it("replaces a cut registry list with the fuller list from the plan", () => {
    const html = page(run(), [folder({ ...list, ...filed, resource_changes_truncated: true })], [{
      text: "", changes: [...list.resource_changes, { address: "aws_a.moved", action: "move" }],
    }]);
    expect(html).toContain("aws_a.moved");
    expect(html).not.toContain("incomplete");
  });
  it("offers the plan only while it is stored", () => {
    const live = page(run(), [folder({ ...filed })]);
    expect(live).toContain("Read changes from the plan");
    expect(live).toMatch(/Plan text<\/button>/);
    const expired = page(run(), [folder({ ...list, ...filed })], undefined, "2020-01-01T00:00:00Z");
    expect(expired).not.toMatch(/Read changes from the plan|aria-expanded="false"[^>]*><span class="op/);
    expect(expired).toContain("aws_a.old");
    expect(page(run(), [folder()])).not.toMatch(/Read changes from the plan|Plan text<\/button>/);
  });
  it("shows what failed, where, and that a read run changed nothing", () => {
    const html = page(run({ status: "failed" }), [folder({
      status: "failed", outcome: { error: "validate exited 1" },
      failure_details: { stage: "validate", summary: "Unsupported <argument>", file: "main.tf", line: 3, error_count: 3 },
    })]);
    expect(html).toContain("Failed at validate: Unsupported &lt;argument&gt;");
    expect(html).toContain("main.tf:3");
    expect(html).toContain("2 more errors in the output.");
    expect(html).toContain("validate exited 1");
    expect(html).toContain("It changed no resources.");
    expect(page(run({ status: "failed" }), [folder({ status: "failed" })])).toContain("No reason was recorded");
  });
  it("shows the explanation of an error and leaves no gap when the API withholds its text", () => {
    const place = { stage: "validate", file: "main.tf", line: 3, error_count: 1 };
    const failed = (failure_details: FolderRecord["failure_details"]) =>
      page(run({ status: "failed" }), [folder({ status: "failed", outcome: { error: "step plan exit_code 1" }, failure_details })]);
    const full = failed({ ...place, summary: "Cycle", detail: "No <argument> named size." });
    expect(full).toContain("Failed at validate: Cycle");
    expect(full).toContain("No &lt;argument&gt; named size.");
    const limited = failed(place);
    expect(limited).toContain("Failed at validate</h3>");
    expect(limited).toContain("Your access does not include the error text.");
    expect(limited).toMatch(/main\.tf:3.*step plan exit_code 1/);
    expect(limited).not.toContain("undefined");
  });
  it.each([
    // The API answers the same reason in the folder row and in its manifest.
    ["withheld text and a place", true, "The folder failed. Your access does not include the error text."],
    ["withheld text and no place", false, "The folder failed. Your access does not include the error text."],
    ["a reason that openci-tf wrote", true, "step failed with exit code 1"],
  ])("says once that the error text is withheld: %s", async (_, placed, reason) => {
    const row = folder({
      status: "failed", outcome: { succeeded: false, error: reason }, manifest_s3_uri: "s3://tmp/m", manifest_sha256: "b".repeat(64),
      ...(placed && { failure_details: { stage: "validate", file: "main.tf", line: 3, error_count: 3 } }),
    });
    const answers: Record<string, unknown> = {
      "/api/runs/run": run({ status: "failed" }),
      "/api/runs/run/folders": { folders: [row] },
      [`/api/runs/run/folders/${row.folder_id}/manifest`]: {
        execution_id: row.execution_id, action: "plan", generated_at: "2026-08-10T12:00:00Z", manifest_s3_uri: row.manifest_s3_uri,
        manifest_sha256: row.manifest_sha256, failure_reason: reason, entries: [],
      },
    };
    vi.stubGlobal("navigator", {});
    vi.stubGlobal("sessionStorage", { getItem: () => "synthetic" });
    vi.stubGlobal("fetch", vi.fn(async (url: string) => Response.json(answers[url])));
    for (const stored of [true, false]) {
      const client = new QueryClient();
      const detail = await client.fetchQuery(runRegistryDetailQueryOptions("run"));
      if (stored) await client.fetchQuery(runManifestQueryOptions("run", detail.folders[0]));
      const html = renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
      client.clear();
      expect(html.match(/Your access does not include the error text\./g)).toHaveLength(1);
      expect(html.split(reason)).toHaveLength(2);
      expect(html).toContain("Fix the cause, then run it again.");
      expect(html.includes("Failed at validate</h3>")).toBe(placed);
      expect(html.includes("main.tf:3")).toBe(placed);
      expect(html.includes("2 more errors in the output.")).toBe(placed);
    }
  });
  it("shows a configuration error once", () => {
    const config = folder({
      folder: "config", account_id: "", status: "infrastructure_error", outcome: { error: "unknown folder: infra/x" },
    });
    const html = page(run({ status: "failed", failure: { stage: "resolve", summary: "unknown folder: infra/x" } }), [config]);
    expect(html.match(/unknown folder: infra\/x/g)).toHaveLength(1);
    expect(html).toContain("Stopped at resolve: unknown folder");
    expect(page(run({ status: "failed" }), [config])).toContain("unknown folder: infra/x");
  });
  it("shows why a run stopped before any folder", () => {
    expect(page(run({ status: "failed", failure: { stage: "resolve", summary: "Unknown folder" } }), []))
      .toContain("Stopped at resolve: Unknown folder");
  });
  it("names recorded people by role and never borrows a pull request author", () => {
    const html = page(run({ requested_by: "sample-a", confirmed_by: "sample-b" }), [folder()]);
    expect(html).toMatch(/Requested by<\/dt><dd>sample-a.*Confirmed by<\/dt><dd>sample-b/);
    expect(page(run({ requested_by: "sample-a", request_source: "pull_request" }), [folder()])).toContain("Opened or pushed by");
    const none = page(run(), [folder({
      unmerged_apply: { pr_number: 2, applied_at: 1, checked_at: 2, pr_state: "open", author: "sample-c" },
    })]);
    expect(none).not.toMatch(/Requested by|Confirmed by/);
  });
  it("shows an apply by what it recorded and never by its plan", () => {
    const failed = { status: "failed", ...list, ...filed };
    const html = page(run({ action: "apply", status: "failed" }), [folder({
      ...failed,
      apply_result: {
        completed: { create: 1, update: 0, delete: 0 }, operations_truncated: true,
        operations: [
          { address: "aws_a.one", action: "create", status: "completed" },
          { address: "aws_a.two", action: "update", status: "failed" },
          { address: "aws_a.three", action: "delete", status: "uncertain" },
        ],
      },
    })]);
    expect(html).toMatch(/aws_a\.one.*Completed.*aws_a\.two.*may be partly done.*aws_a\.three.*no result printed/);
    expect(html).toContain("did not print final totals");
    expect(html).toContain("Some resources may already have changed");
    expect(html).not.toMatch(/aws_a\.old|changed no resources/);
    expect(page(run({ action: "destroy", status: "failed" }), [folder(failed)])).toContain("the outcome is unknown");
  });
});

describe("plan expiry while the page is open", () => {
  const expiry = Date.parse("2030-01-01T00:00:00Z");
  const at = new Date(expiry).toISOString();
  const gone = "The plan text has expired. Run a new plan to read it again.";
  const filed = folder({
    manifest_s3_uri: "s3://tmp/m", manifest_sha256: "b".repeat(64), plan_counts: counts(0, 1, 0),
    resource_changes: [{ address: "aws_a.kept", action: "update" }],
  });
  const first: PlanPage = {
    text: "first synthetic page", next_line: 2, expires_at: at,
    changes: [{ address: "aws_a.kept", action: "update", fields: [{ path: "size", change: "update", before: "old-field", after: "new-field" }] }],
  };
  const second: PlanPage = { text: "second synthetic page", expires_at: at };
  const secrets = /synthetic page|old-field|new-field/;
  const json = (body: unknown, status = 200) => Response.json(body, { status, headers: { Date: new Date().toUTCString() } });

  /** Opens the run page ten seconds before the plan expires. `plan` answers each plan request. */
  async function open(plan: (url: string) => Response | Promise<Response>, {
    client = new QueryClient(), manifest = true, file,
  }: { client?: QueryClient; manifest?: boolean; file?: () => Response | Promise<Response> } = {}) {
    vi.useFakeTimers({ now: expiry - 10_000, toFake: ["Date", "setInterval", "clearInterval"] });
    const dom = testDom();
    const asked: string[] = [];
    vi.stubGlobal("window", dom.window);
    vi.stubGlobal("document", dom.document);
    vi.stubGlobal("navigator", { userAgent: "" });
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("sessionStorage", { getItem: () => "synthetic" });
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.includes("view=plan")) {
        asked.push(url);
        return plan(url);
      }
      if (url.includes("artifacts?name=")) {
        asked.push(url);
        return file!();
      }
      if (url.endsWith("/manifest")) return manifest ? json({
        execution_id: filed.execution_id, action: "plan", generated_at: "2029-12-31T00:00:00Z",
        manifest_s3_uri: filed.manifest_s3_uri, manifest_sha256: filed.manifest_sha256,
        entries: ["tf/plan.out", ...(file ? ["init.out"] : [])].map((name) => (
          { name, s3_uri: "s3://tmp/x", content_type: "text/plain", size: 1, checksum: "c".repeat(64), expires_at: at })),
      }) : json({ error: "denied" }, 403);
      return json(url.endsWith("/folders") ? { folders: [filed] } : run());
    }));
    client.setDefaultOptions({ queries: { retry: false } });
    const { createRoot } = await import("react-dom/client");
    const root = createRoot(dom.root as unknown as Element);
    const settle = () => act(async () => { for (let i = 0; i < 5; i++) await new Promise((done) => setTimeout(done)); });
    const button = (label: string) => dom.root.all("button").find((b) => b.textContent.includes(label));
    await act(async () => root.render(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>));
    const loaded = manifest ? "Files (" : "Manifest unavailable";
    for (let i = 0; i < 50 && !dom.root.textContent.includes(loaded); i++) await settle();
    expect(dom.root.textContent).toContain(loaded);
    return {
      client, asked, dom, button, settle,
      text: () => dom.root.textContent,
      click: async (label: string) => {
        const target = button(label);
        if (!target) throw new Error(`no button ${label}`);
        await act(async () => dom.click(target));
        await settle();
      },
      close: () => act(async () => root.unmount()),
    };
  }
  const pages = (url: string) => json(url.includes("line=2") ? second : first);
  const tick = () => act(async () => { vi.advanceTimersByTime(1_000); });

  it("closes an open change at the recorded time and keeps the registry summary", async () => {
    const view = await open(pages);
    await view.click("aws_a.kept");
    vi.setSystemTime(expiry - 2_000);
    await tick();
    expect(view.text()).toMatch(/old-field.*new-field/);
    await tick();
    expect(view.text()).not.toMatch(secrets);
    expect(view.text()).toContain("aws_a.kept");
    expect(view.text()).toContain("1 of 1 shown");
    expect(view.text().split(gone)).toHaveLength(2);
    expect(view.button("aws_a.kept")).toBeUndefined();
    expect(view.asked).toHaveLength(1);
    await view.close();
  });
  it("removes every loaded page of the plan text with its copy and load buttons", async () => {
    const view = await open(pages);
    await view.click("Plan text");
    expect(view.button("Load more")).toBeDefined();
    await view.click("Load more");
    expect(view.text()).toMatch(/first synthetic page.*second synthetic page/s);
    const copies = view.dom.root.all("button").length;
    vi.setSystemTime(expiry);
    await tick();
    expect(view.text()).not.toMatch(secrets);
    expect(view.text()).toContain(gone);
    expect(view.dom.root.all("button").length).toBe(copies - 1);
    expect(view.dom.root.all("pre")).toEqual([]);
    await view.close();
  });
  it.each(["visibilitychange", "pageshow", "focus"])("hides the plan on %s before a late timer runs", async (event) => {
    const view = await open(pages);
    await view.click("Plan text");
    vi.setSystemTime(expiry + 60_000);
    expect(view.text()).toMatch(secrets);
    await act(async () => { (event === "visibilitychange" ? view.dom.document : view.dom.window).dispatchEvent(new Event(event)); });
    expect(view.text()).not.toMatch(secrets);
    expect(view.text()).toContain(gone);
    await view.close();
  });
  it("does not reopen a change or ask again when the timer is late", async () => {
    const view = await open(pages);
    await view.click("aws_a.kept");
    await view.click("aws_a.kept");
    expect(view.text()).not.toMatch(secrets);
    vi.setSystemTime(expiry);
    await view.click("aws_a.kept");
    expect(view.text()).not.toMatch(secrets);
    expect(view.text()).toContain(gone);
    await view.click("Plan text");
    expect(view.text()).not.toMatch(secrets);
    expect(view.asked).toHaveLength(1);
    await view.close();
  });
  it("sends no first request once the plan has expired", async () => {
    const view = await open(pages);
    vi.setSystemTime(expiry);
    await view.click("aws_a.kept");
    await view.click("Plan text");
    expect(view.text()).toContain(gone);
    expect(view.asked).toEqual([]);
    await view.close();
  });
  it.each([["first", "Plan text", true], ["next", "Load more", true], ["first, with no manifest,", "Plan text", false]] as const)(
    "never shows the %s page when its answer comes after the expiry", async (_, label, manifest) => {
      let answer = (_: Response) => {};
      const late = new Promise<Response>((done) => { answer = done; });
      const view = await open((url) => (label === "Load more" && !url.includes("line=2") ? json(first) : late), { manifest });
      await view.click("Plan text");
      if (label === "Load more") await view.click(label);
      vi.setSystemTime(expiry);
      answer(json(label === "Load more" ? second : first));
      await view.settle();
      expect(view.text()).not.toMatch(secrets);
      expect(view.text()).toContain(gone);
      await view.click("Changes");
      expect(view.text()).not.toMatch(secrets);
      await view.close();
    });
  it("hides the loaded pages when the API says the plan has expired", async () => {
    const view = await open((url) => (url.includes("line=2") ? json({ error: "artifact expired" }, 410) : json(first)));
    await view.click("Plan text");
    await view.click("Load more");
    expect(view.text()).not.toMatch(secrets);
    expect(view.text().split(gone).length).toBeGreaterThan(1);
    await view.close();
  });
  it("shows no cached plan to someone who comes back to the run later", async () => {
    const view = await open(pages);
    await view.click("aws_a.kept");
    await view.close();
    const client = view.client;
    const html = () => renderToStaticMarkup(<QueryClientProvider client={client}><RunDetail /></QueryClientProvider>);
    expect(html()).toContain('aria-expanded="false"');
    vi.setSystemTime(expiry);
    expect(html()).not.toContain('aria-expanded="false"');
    expect(html()).toContain(gone);
    client.clear();
  });

  const denied = "Your access may not include it, or the stored file has expired.";
  const missing = "The stored plan text is missing or did not pass its check.";
  const failed = "The plan text could not be read.";
  const last = (url: string) => url.includes("line=2");
  const refocus = () => act(async () => {
    focusManager.setFocused(false);
    onlineManager.setOnline(false);
    focusManager.setFocused(true);
    onlineManager.setOnline(true);
  });

  it.each([[403, denied], [404, missing], [410, gone]] as const)("withdraws every loaded page from both tabs on a later HTTP %i", async (status, message) => {
    const view = await open((url) => (last(url) ? json({ error: "synthetic refusal" }, status) : json(first)));
    await view.click("aws_a.kept");
    expect(view.text()).toMatch(/old-field.*new-field/);
    await view.click("Plan text");
    expect(view.text()).toContain("first synthetic page");
    await view.click("Load more");
    const withdrawn = () => {
      expect(view.text()).not.toMatch(secrets);
      expect(view.text()).not.toContain("Checked against");
      expect(view.dom.root.all("pre")).toEqual([]);
      expect(view.button("Load more")).toBeUndefined();
      expect(view.button("Try again")).toBeUndefined();
      for (const other of [denied, missing, gone, failed]) expect(view.text().includes(other)).toBe(other === message);
    };
    withdrawn();
    await view.click("Changes");
    withdrawn();
    expect(view.text()).toContain("aws_a.kept");
    expect(view.text()).toContain("1 of 1 shown");
    await view.click("Plan text");
    withdrawn();
    expect(view.asked).toHaveLength(2);
    await view.close();
  });
  it.each([403, 404, 410])("keeps the plan withdrawn after HTTP %i when the page regains focus or the network", async (status) => {
    let answer = (url: string) => (last(url) ? json({ error: "synthetic refusal" }, status) : json(first));
    const view = await open((url) => answer(url));
    await view.click("Plan text");
    await view.click("Load more");
    for (const next of [() => json({ error: "synthetic outage" }, 503), () => json(first)]) {
      answer = next;
      await refocus();
      await view.settle();
      expect(view.text()).not.toMatch(secrets);
      expect(view.text()).not.toContain(failed);
    }
    expect(view.asked).toHaveLength(2);
    await view.close();
  });
  it("asks again from the first page after a refusal, and an outage then shows nothing old", async () => {
    let answer = (url: string) => (last(url) ? json({ error: "synthetic refusal" }, 403) : json(first));
    const view = await open((url) => answer(url));
    await view.click("Plan text");
    await view.click("Load more");
    await view.close();
    answer = () => json({ error: "synthetic outage" }, 503);
    const back = await open((url) => answer(url), { client: view.client });
    expect(back.text()).not.toMatch(secrets);
    await back.click("Plan text");
    expect(back.text()).not.toMatch(secrets);
    expect(back.text()).toContain(failed);
    answer = pages;
    await back.click("Try again");
    expect(back.text()).toContain("first synthetic page");
    expect(back.asked.some(last)).toBe(false);
    await back.close();
  });
  it.each(["a service failure", "a lost connection"])("keeps the loaded pages through %s and obeys a refusal on the retry", async (kind) => {
    let answer = (): Response => {
      if (kind === "a lost connection") throw new TypeError("synthetic network loss");
      return json({ error: "synthetic outage" }, 503);
    };
    const view = await open((url) => (last(url) ? answer() : json(first)));
    await view.click("aws_a.kept");
    await view.click("Plan text");
    await view.click("Load more");
    expect(view.text()).toContain("first synthetic page");
    expect(view.text()).toContain(failed);
    await view.click("Changes");
    expect(view.text()).toMatch(/old-field.*new-field/);
    await view.click("Plan text");
    answer = () => json({ error: "synthetic refusal" }, 403);
    await view.click("Try again");
    expect(view.text()).not.toMatch(secrets);
    expect(view.text()).toContain(denied);
    expect(view.text()).not.toContain(failed);
    await view.close();
  });

  const output = "synthetic file body";
  const filedOutput = () => json({ content_type: "text/plain", body: output });
  it("does not show an expired file again when the timer is late", async () => {
    const view = await open(pages, { file: filedOutput });
    await view.click("View output");
    expect(view.text()).toContain(output);
    await view.click("Hide output");
    expect(view.text()).not.toContain(output);
    vi.setSystemTime(expiry);
    await view.click("View output");
    expect(view.text()).not.toContain(output);
    expect(view.text()).toContain("Artifact expired.");
    expect(view.asked).toHaveLength(1);
    await view.close();
  });
  it("hides an expired file when its folded row is opened again before the timer", async () => {
    const view = await open(pages, { file: filedOutput });
    await view.click("View output");
    vi.setSystemTime(expiry);
    const row = view.dom.root.all("summary").find((item) => item.textContent.includes("init.out"))!;
    await act(async () => view.dom.click(row));
    expect(view.text()).not.toContain(output);
    expect(view.text()).toContain("Artifact expired.");
    await view.close();
  });
  it("never shows a file when its answer comes after the expiry", async () => {
    let answer = (_: Response) => {};
    const view = await open(pages, { file: () => new Promise<Response>((done) => { answer = done; }) });
    await view.click("View output");
    vi.setSystemTime(expiry);
    answer(filedOutput());
    await view.settle();
    expect(view.text()).not.toContain(output);
    expect(view.text()).toContain("Artifact expired.");
    await view.close();
  });
  it("keeps a refused file hidden when it is opened again during an outage", async () => {
    let answer = filedOutput;
    const view = await open(pages, { file: () => answer() });
    await view.click("View output");
    for (const status of [403, 503]) {
      await view.click("Hide output");
      answer = () => json({ error: "synthetic refusal" }, status);
      await view.click("View output");
      expect(view.text()).not.toContain(output);
    }
    await view.close();
  });
});
