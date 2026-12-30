// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { advanceCursor, CursorPagination, retreatCursor } from "./Pagination";
import { HelpGuide } from "./AppShell";
import { RunStateEvidence } from "./Activity";
import { ApiError } from "./api";
import { RunSubmissionError } from "./NewRun";

function stateHtml(run: { action: "plan" | "drift" | "report"; status: string; drift_detected?: boolean }): string {
  return renderToStaticMarkup(<RunStateEvidence run={run} />);
}

describe("authoritative drift rendering", () => {
  it("renders detected, clean, and legacy-unknown drift results honestly", () => {
    expect(stateHtml({ action: "drift", status: "succeeded", drift_detected: true })).toContain("DRIFT");

    const clean = stateHtml({ action: "drift", status: "succeeded", drift_detected: false });
    expect(clean).toContain("COMPLETE");
    expect(clean).toContain("DRIFT RESULT · CLEAN");

    const unknown = stateHtml({ action: "drift", status: "succeeded" });
    expect(unknown).toContain("COMPLETE");
    expect(unknown).toContain("DRIFT RESULT UNKNOWN");
  });

  it("lets terminal failure dominate a detected drift result", () => {
    const html = stateHtml({ action: "drift", status: "failed", drift_detected: true });
    expect(html).toContain("FAILED");
    expect(html).not.toContain("Run state: DRIFT");
  });
});

describe("bounded cursor pagination", () => {
  it("round-trips opaque cursors through a bounded previous-page history", () => {
    const second = advanceCursor({}, "opaque:first");
    const third = advanceCursor(second, "opaque:second");
    expect(third).toEqual({ cursor: "opaque:second", history: ["", "opaque:first"] });
    expect(retreatCursor(third)).toEqual({ cursor: "opaque:first", history: [""] });
    expect(retreatCursor(retreatCursor(third))).toEqual({ cursor: undefined, history: undefined });
  });

  it("renders truthful next and previous controls", () => {
    const html = renderToStaticMarkup(
      <CursorPagination
        page={2}
        hasNext
        hasPrevious
        label="Account reference"
        onNext={() => undefined}
        onPrevious={() => undefined}
      />,
    );
    expect(html).toContain("PREVIOUS BOUNDED PAGE");
    expect(html).toContain("BOUNDED PAGE 2");
    expect(html).toContain("NEXT BOUNDED PAGE");
    expect(html).toContain("Account reference bounded pagination");
  });
});

describe("console help", () => {
  it("reveals the shortcut list only when the disclosure opens", () => {
    const guide = HelpGuide({ shortcuts: false });
    const details = guide.props.children.find((child: JSX.Element) => child.type === "details");
    const currentTarget = { open: false, scrollIntoView: vi.fn() };
    details.props.onToggle({ currentTarget });
    expect(currentTarget.scrollIntoView).not.toHaveBeenCalled();
    currentTarget.open = true;
    details.props.onToggle({ currentTarget });
    expect(currentTarget.scrollIntoView).toHaveBeenCalledWith({ block: "nearest" });
  });

  it.each([false, true])("keeps shortcuts inside the PR guide with shortcuts open = %s", (shortcuts) => {
    const html = renderToStaticMarkup(<HelpGuide shortcuts={shortcuts} />);
    expect(html).toMatch(/tf report.*<details.*<summary>Keyboard shortcuts.*<kbd>\/<\/kbd> Search runs or drift.*<\/details>/);
    expect(html.includes("<details open")).toBe(shortcuts);
  });
});

describe("New run recovery", () => {
  function refusal(status: number, error: string) {
    return renderToStaticMarkup(<RunSubmissionError error={new ApiError(status, JSON.stringify({ error }))} />);
  }

  it("only suggests a new key for a different request under an existing key", () => {
    const conflict = refusal(409, "idempotency key reused with different request payload");
    expect(conflict).toContain("unused idempotency key");
    expect(conflict).not.toContain("same idempotency key");
    expect(refusal(409, "another conflict")).not.toContain("unused idempotency key");
  });

  it("explains key syntax separately from other validation errors", () => {
    expect(refusal(400, "idempotency_key is invalid")).toContain("8 to 128");
    const other = refusal(400, "invalid folder path");
    expect(other).toContain("invalid folder path");
    expect(other).toContain("Correct");
    expect(other).not.toContain("idempotency key");
  });

  it.each([new TypeError("fetch failed"), new ApiError(502, "upstream API unavailable")])(
    "keeps the original request and key together when delivery is uncertain", (error) => {
      const html = renderToStaticMarkup(<RunSubmissionError error={error} />);
      expect(html).toContain("original request unchanged");
      expect(html).toContain("same idempotency key");
      expect(html).not.toContain("Run not accepted");
    },
  );
});
