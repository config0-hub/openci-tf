// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { finding, folderLocked, isMutation, isPlan, mutationPhase, recordedTotals, stoppedBeforeFolders } from "./registry";
import { runState, type FieldChange, type FolderRecord, type PlanCounts, type ResourceChange, type RunRecord } from "./types";

// The review order. What a person can lose comes first.
const symbols = {
  delete: "-", replace: "-/+", forget: "x", update: "~", create: "+", import: "i", move: "→", read: "<=",
} as const;
type ChangeKind = keyof typeof symbols;
const order = Object.keys(symbols);
const isKind = (action: string): action is ChangeKind => order.includes(action);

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
  const value = field[side];
  const unknown = side === "after" && field.unknown_after_apply;
  // A new field had no old value, and a removed one has no new value, whatever the other side holds.
  if (value === undefined && !unknown && field.change === (side === "before" ? "add" : "remove")) return { text: "Not set" };
  if (field.sensitive) return { text: "Sensitive, not shown" };
  if (unknown) return { text: "Known after apply" };
  if (field.multiline) return { text: "Several lines, see Plan text" };
  return value === undefined ? { text: "Not recorded" } : { text: value, literal: true };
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
  const headline = `${run.action === "apply" ? "Apply" : "Destroy"} finished`;
  const totals = recordedTotals(run, folders);
  if (!totals || totals.note) return { headline, detail: "Not every folder recorded totals. See each folder." };
  return { headline, detail: `Recorded ${totals.add} added, ${totals.change} changed, ${totals.destroy} destroyed.` };
}

function mutationRisk(run: RunRecord, folders: FolderRecord[]): Omit<Risk, "folders"> {
  const active = runState(run) === "in-progress";
  const phase = mutationPhase(run, folders);
  if (phase === "request")
    return {
      level: "neutral", headline: "This request changed nothing",
      detail: `It only asked for a confirmation on the pull request. A confirmed ${run.action} is a run of its own.`,
    };
  if (stoppedBeforeFolders(run, folders))
    return {
      level: "neutral", headline: "Not started",
      detail: "This run stopped before it started a folder, so it changed nothing.",
    };
  if (!phase)
    return {
      level: "warn", headline: "Result not known",
      detail: `The record does not show whether this run only asked for the ${run.action} or carried it out. Check the pull request.`,
    };
  if (active) return { level: "warn", headline: "Resources may be changing", detail: `The ${run.action} is still running.` };
  if (!folders.length)
    return {
      level: "warn", headline: "No folder result was recorded",
      detail: "That does not prove that nothing changed. Check the pull request and the target state.",
    };
  if (folders.length >= (run.folder_count ?? 0) && folders.every((folder) => folderLocked(run, folder)))
    return {
      level: "neutral", headline: "Not started",
      detail: `Another run held ${folders.length === 1 ? "the folder" : "every folder"}, so this run changed nothing.`,
    };
  if (runState(run) === "complete") return { level: "neutral", ...appliedTotals(run, folders) };
  return {
    level: "warn", headline: "Resources may have changed",
    detail: `Check the target state before you repeat the ${run.action}.`,
  };
}

/** Split deletions from replacements the way the pull request comment does, and only when every list proves it. */
function removalWords(folders: FolderRecord[]): string | undefined {
  let deleted = 0, replaced = 0;
  for (const { plan_counts: counts, resource_changes: changes, resource_changes_truncated: cut } of folders) {
    if (!counts || !(counts.add || counts.change || counts.destroy)) continue;
    if (!changes || cut) return;
    const count = (action: string) => changes.filter((change) => change.action === action).length;
    const replace = count("replace");
    if (count("create") + replace !== counts.add || count("update") !== counts.change || count("delete") + replace !== counts.destroy)
      return;
    deleted += count("delete");
    replaced += replace;
  }
  return [deleted && `${deleted} to delete`, replaced && `${replaced} to replace`].filter(Boolean).join(", ");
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
  if (isMutation(run)) return { ...mutationRisk(run, folders), folders: [] };
  const known = folders.filter((folder) => folder.plan_counts && !folderLocked(run, folder));
  const total = Math.max(folders.length, run.folder_count ?? 0);
  const missing = total - known.length;
  const destroying = known.filter((folder) => folder.plan_counts!.destroy > 0);
  const destroys = destroying.reduce((sum, folder) => sum + folder.plan_counts!.destroy, 0);
  const gap = missing ? `${missing} of ${total} folders ${missing === 1 ? "has" : "have"} no totals.` : "";
  const pending = active ? "The run is not finished." : "";
  const say = (...parts: string[]) => parts.filter(Boolean).join(" ");
  if (destroys) {
    const split = removalWords(known);
    const drift = run.action === "drift";
    return {
      level: "bad", headline: split ?? `${destroys} to destroy`, folders: destroying,
      detail: split !== undefined
        ? say(drift ? "If the code is applied now." : "", gap, pending)
        : say(drift ? "If the code is applied now, replacements included." : "Replacements included.", gap, pending),
    };
  }
  if (finding(run) === "Clean") return { level: "ok", headline: "No drift to correct", detail: "", folders: [] };
  if (!known.length || !isPlan(run) && run.action !== "drift")
    return { level: "neutral", headline: "Deletions not known", detail: say("No plan totals were recorded.", pending), folders: [] };
  if (missing || active)
    return { level: "warn", headline: "No deletions in the known totals", detail: say(gap, pending), folders: [] };
  return { level: "ok", headline: "Nothing to destroy", detail: "Every folder has plan totals.", folders: [] };
}
