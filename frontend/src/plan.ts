// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { finding, folderLocked, isPlan } from "./registry";
import { runState, type FieldChange, type FolderRecord, type PlanCounts, type ResourceChange, type RunRecord } from "./types";

// The review order. What a person can lose comes first.
const symbols = {
  delete: "-", replace: "-/+", forget: "x", update: "~", create: "+", import: "i", move: "→", read: "<=",
} as const;
type ChangeKind = keyof typeof symbols;
const order = Object.keys(symbols);
const isKind = (action: string): action is ChangeKind => order.includes(action);

export const isMutation = (run: RunRecord) => run.action === "apply" || run.action === "destroy";
// An action this console does not know could remove something, so it sorts and filters as if it did.
export const isDestructive = (action: string) => !isKind(action) || action === "delete" || action === "replace";
export const changeClass = (action: string) => "op k-" + (isKind(action) ? action : "unknown");
export const changeSymbol = (action: string, replaceOrder?: string) =>
  replaceOrder === "create_then_delete" ? "+/-" : isKind(action) ? symbols[action] : "?";

/** Give each row a key that survives a reload. Masked addresses can repeat, so count them. */
export function keyed<T extends ResourceChange>(changes: T[]): Array<T & { key: string }> {
  const seen = new Map<string, number>();
  return changes.map((change) => {
    const name = `${change.action} ${change.address}`;
    const count = (seen.get(name) ?? 0) + 1;
    seen.set(name, count);
    return { ...change, key: `${name} ${count}` };
  });
}

export function selectChanges<T extends ResourceChange>(changes: T[], query: string, destructiveOnly: boolean): T[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  return changes
    .filter(({ address, action }) => {
      const text = `${address} ${action}`.toLowerCase();
      return (!destructiveOnly || isDestructive(action)) && words.every((word) => text.includes(word));
    })
    .sort((a, b) => order.indexOf(a.action) - order.indexOf(b.action));
}

/** Count each action in the review order. */
export function countActions(changes: ResourceChange[]): Array<[string, number]> {
  const counts = new Map<string, number>();
  for (const { action } of selectChanges(changes, "", false)) counts.set(action, (counts.get(action) ?? 0) + 1);
  return [...counts];
}

/** Say how replacements sit inside the totals. Only a complete list gives their number. */
export function replacementNote(counts: PlanCounts, changes: ResourceChange[] | undefined, complete: boolean) {
  if (!counts.add || !counts.destroy) return;
  if (!changes || !complete) return "A replacement counts in both add and destroy. Their number is not known here.";
  const replaced = changes.filter((change) => change.action === "replace").length;
  if (replaced) return `${replaced} replacement${replaced === 1 ? " counts" : "s count"} in both add and destroy.`;
}

/** Say why no row is left. Only a complete list that fits the totals proves there is no deletion. */
export function emptyListNote(destructiveOnly: boolean, incomplete: boolean, counts: PlanCounts | undefined) {
  if (!destructiveOnly) return "No change matches.";
  if (incomplete) return "No deletion or replacement is listed, but the list is incomplete.";
  if (counts?.destroy) return `No deletion or replacement is listed, but the plan counts ${counts.destroy} to destroy.`;
  return "No deletions or replacements.";
}

/** What to show for one side of a field. A sensitive value is never shown, even if one was sent. */
export function fieldValue(field: FieldChange, side: "before" | "after"): { text: string; literal?: boolean } {
  if (field.sensitive) return { text: "Sensitive, not shown" };
  if (side === "after" && field.unknown_after_apply) return { text: "Known after apply" };
  if (field.multiline) return { text: "Several lines, see Plan text" };
  const value = field[side];
  if (value !== undefined) return { text: value, literal: true };
  return { text: field.change === (side === "before" ? "add" : "remove") ? "Not set" : "Not recorded" };
}

const symbol = /^\s*(-\/\+|\+\/-|<=|[-+~])(?=\s)/;
const symbolKinds: Record<string, string> = {
  "-/+": "replace", "+/-": "replace", "<=": "read", "-": "delete", "+": "create", "~": "update",
};
/** Color one line by the symbol Terraform or OpenTofu printed. The text itself never changes. */
export function planLine(line: string): string | undefined {
  const match = symbol.exec(line);
  if (match) return "k-" + symbolKinds[match[1]];
  if (/^ {1,2}# \S/.test(line)) return "k-heading";
  if (/^(Plan:|No changes\.)/.test(line)) return "k-heading";
}

function appliedTotals(run: RunRecord, folders: FolderRecord[]) {
  const totals = folders.flatMap((folder) => folder.apply_result?.totals ?? []);
  const headline = `${run.action === "apply" ? "Apply" : "Destroy"} finished`;
  if (!totals.length || totals.length < Math.max(folders.length, run.folder_count ?? 0))
    return { headline, detail: "Not every folder recorded totals. See each folder." };
  const sum = (key: keyof PlanCounts) => totals.reduce((count, item) => count + item[key], 0);
  return { headline, detail: `Recorded ${sum("add")} added, ${sum("change")} changed, ${sum("destroy")} destroyed.` };
}

export interface Risk {
  level: "bad" | "warn" | "ok" | "neutral";
  headline: string;
  detail: string;
  folders: FolderRecord[];
}
/** Answer "can this remove something?" and never call missing totals safe. */
export function runRisk(run: RunRecord, folders: FolderRecord[]): Risk {
  const active = runState(run) === "in-progress";
  if (isMutation(run)) {
    return active
      ? { level: "warn", headline: "Resources may be changing", detail: `The ${run.action} is still running.`, folders: [] }
      : runState(run) === "complete"
        ? { level: "neutral", ...appliedTotals(run, folders), folders: [] }
        : {
            level: "warn", headline: "Resources may have changed", folders: [],
            detail: `Check the target state before you repeat the ${run.action}.`,
          };
  }
  const known = folders.filter((folder) => folder.plan_counts && !folderLocked(run, folder));
  const total = Math.max(folders.length, run.folder_count ?? 0);
  const missing = total - known.length;
  const destroying = known.filter((folder) => folder.plan_counts!.destroy > 0);
  const destroys = destroying.reduce((sum, folder) => sum + folder.plan_counts!.destroy, 0);
  const gap = missing ? `${missing} of ${total} folders ${missing === 1 ? "has" : "have"} no totals.` : "";
  const pending = active ? "The run is not finished." : "";
  const say = (...parts: string[]) => parts.filter(Boolean).join(" ");
  if (destroys)
    return {
      level: "bad", headline: `${destroys} to destroy`, folders: destroying,
      detail: say(run.action === "drift" ? "If the code is applied now, replacements included." : "Replacements included.", gap, pending),
    };
  if (finding(run) === "Clean") return { level: "ok", headline: "No drift to correct", detail: "", folders: [] };
  if (!known.length || !isPlan(run) && run.action !== "drift")
    return { level: "neutral", headline: "Deletions not known", detail: say("No plan totals were recorded.", pending), folders: [] };
  if (missing || active)
    return { level: "warn", headline: "No deletions in the known totals", detail: say(gap, pending), folders: [] };
  return { level: "ok", headline: "Nothing to destroy", detail: "Every folder has plan totals.", folders: [] };
}
