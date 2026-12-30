// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AccountRow, GateLedger, LocksPage } from "./AdminScreens";
import { ApiError, listLocks } from "./api";
import type { GatesResponse } from "./admin-contract";

const sha = "0123456789abcdef0123456789abcdef01234567";

vi.mock("@tanstack/react-router", () => ({ useSearch: () => ({}), useNavigate: () => vi.fn() }));

afterEach(() => vi.unstubAllGlobals());

it("distinguishes elapsed locks from an empty response and a partial page", async () => {
  const client = new QueryClient();
  const render = () => renderToStaticMarkup(<QueryClientProvider client={client}><LocksPage /></QueryClientProvider>);
  const key = ["locks", undefined];
  const locks = [{ repo_name: "org/app", folder: "infra", holder_execution_id: "one", expires_at: 1 }];
  vi.stubGlobal("sessionStorage", { getItem: () => "unit-token" });
  vi.stubGlobal("fetch", async () => Response.json({ locks }, { headers: { Date: new Date().toUTCString() } }));
  client.setQueryData(key, await listLocks());
  expect(render()).toMatch(/No unexpired locks.*Refresh/);
  client.setQueryData(key, { locks: [] });
  expect(render()).toMatch(/server reported no active locks/i);
  client.setQueryData(key, { locks: [], cursor: "next" });
  expect(render()).toContain("No records on this page");
  client.clear();
});

it("directs denied admin reads to the installation administrator and keeps Retry", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, retryOnMount: false } } });
  await client.prefetchQuery({
    queryKey: ["locks", undefined],
    queryFn: async () => { throw new ApiError(403, "forbidden"); },
  });
  const html = renderToStaticMarkup(<QueryClientProvider client={client}><LocksPage /></QueryClientProvider>);
  expect(html).toMatch(/role="alert".*console role.*installation administrator.*Retry/s);
  client.clear();
});

describe("documented admin response rendering", () => {
  it("renders the stored account role name without invented ARN fields", () => {
    const html = renderToStaticMarkup(
      <ol><AccountRow account={{ alias: "production", account_id: "123456789012", role_name: "openci-tf-executor-remote" }} index={0} /></ol>,
    );

    expect(html).toContain("production");
    expect(html).toContain("123456789012");
    expect(html).toContain("ROLE NAME");
    expect(html).toContain("openci-tf-executor-remote");
    expect(html).not.toContain("HUB ROLE");
    expect(html).not.toContain("TARGET ROLE");
  });

  it("renders latest-run gate observations with SHA and observed-at provenance", () => {
    const gates: GatesResponse = {
      enable_apply: false,
      folders_source: "latest-run-observation",
      folders: [{
        repo_name: "org/repo",
        folder: "infra/vpc",
        trigger_id: "repo-prod",
        run_id: "run-123",
        source_sha: sha,
        apply: true,
        destroy: false,
        observed_at: 1_700_000_000,
      }],
    };
    const html = renderToStaticMarkup(<GateLedger gates={gates} />);

    expect(html).toContain("PER-FOLDER STATE OBSERVED AT LAST RUN");
    expect(html).toContain("SOURCE: PINNED REPO CONFIG");
    expect(html).toContain(sha);
    expect(html).toContain("14 Nov 2023");
    expect(html).toContain("run-123 · repo-prod");
    expect(html).not.toContain("NO FOLDER OPT-INS");
  });

  it("renders an empty observation page as unavailable rather than opted out", () => {
    const html = renderToStaticMarkup(
      <GateLedger gates={{ enable_apply: false, folders_source: "latest-run-observation", folders: [] }} />,
    );

    expect(html).toContain("PER-FOLDER GATE STATE UNAVAILABLE");
    expect(html).toContain("ABSENT ROW DOES NOT MEAN OPTED OUT");
    expect(html).not.toContain("NO FOLDER OPT-INS");
  });
});

it("does not present the retired installation flag as an account decision",()=>{
  const html=renderToStaticMarkup(<GateLedger gates={{enable_apply:false,enable_apply_scope:"per-account",folders_source:"latest-run-observation",folders:[]}}/>);
  expect(html).toContain("per account");
  expect(html).not.toContain("DISABLED");
});
