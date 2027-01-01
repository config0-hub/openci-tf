// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useId, useLayoutEffect, useRef, useState, type MouseEvent } from "react";
import { Age, Copy, executionWord, Icon, listWord, Result, RunIcon, RunLink, RunStateEvidence, Source, Status, utc, verb } from "./Activity";
import { execution, type Row } from "./registry";

export const needsAttention = (r: Row) =>
  execution(r.run) === "Failed" || (!r.rechecked && (r.result === "Unknown" || r.result === "Drifted"));
export function openRow(event: MouseEvent<HTMLElement>) {
  if ((event.target as HTMLElement).closest("button,a,.info") || window.getSelection()?.toString()) return;
  event.currentTarget.querySelector<HTMLAnchorElement>(".open")?.click();
}

function Leaf({ row, now }: { row: Row; now?: number }) {
  const [open, set] = useState(false);
  const id = useId();
  const { run, target, folders } = row;
  return (
    <li className="leaf" onClick={openRow}>
      <div className="leaf-line">
        <div className="run">
          <div className="identity">
            <span className="leaf-name">
              <RunIcon run={run} />
              <RunLink row={row}>{target}</RunLink>
            </span>
            <Status label={execution(run)}>{executionWord(run, execution(run))}</Status>
          </div>
          <div className="meta">
            <strong>{verb(run)}</strong>
            <Source run={run} />
            <span className="mono" title={run.commit_hash}>
              <Icon name="git-commit-horizontal" size={14} />
              {run.commit_hash.slice(0, 7)}
            </span>
            <Age run={run} now={now} />
          </div>
        </div>
        <div className="out">
          <Result row={row} words />
        </div>
        <button
          className="expand"
          aria-expanded={open}
          aria-controls={id}
          aria-label={`Run info for ${target}, ${run.run_id}`}
          onClick={() => set(!open)}
        >
          Info <Icon name="chevron-down" />
        </button>
      </div>
      <div id={id} className="info" hidden={!open}>
        <dl>
          <div>
            <dt>Run ID</dt>
            <dd>
              <code>{run.run_id}</code>
              <Copy value={run.run_id} label="run ID" />
            </dd>
          </div>
          <div>
            <dt>Trigger</dt>
            <dd>{run.trigger_id}</dd>
          </div>
          <div>
            <dt>Registry</dt>
            <dd>
              <RunStateEvidence run={run} />
            </dd>
          </div>
          {!!folders.length && (
            <div>
              <dt>Folders</dt>
              <dd>{folders.map((f) => f.folder).join(", ")}</dd>
            </div>
          )}
          <div>
            <dt>Started</dt>
            <dd>{utc(run.created_at)}</dd>
          </div>
          <div>
            <dt>Retained to</dt>
            <dd>{utc(run.expire_ttl)}</dd>
          </div>
        </dl>
        <RunLink row={row} className="link">
          View run <Icon name="arrow-right" />
        </RunLink>
      </div>
    </li>
  );
}
function Branch({ repo, rows, now }: { repo: string; rows: Row[]; now?: number }) {
  const [open, set] = useState(true);
  const id = useId();
  const outcomes = rows.map((row) =>
    execution(row.run) === "Failed" ? "Failed" : (row.result ?? execution(row.run)),
  );
  const summary = outcomes.map((word, i) => listWord(rows[i].run, word)).join(", ");
  return (
    <section className="branch" aria-label={repo}>
      <h3>
        <button
          className="repo-node"
          aria-expanded={open}
          aria-controls={id}
          title={summary}
          onClick={() => set(!open)}
        >
          <span className="repo-head">
            <Icon name="folder" size={19} />
            <span className="repo-label">Repository</span>
            <b>{rows.length}</b>
            <Icon name="chevron-down" />
          </span>
          <code>{repo}</code>
          <span className="bar" role="img" aria-label={summary}>
            {outcomes.map((word, i) => (
              <i
                key={rows[i].key}
                className={
                  (word === "Clean" && (rows[i].historical || rows[i].recencyUnknown)) ||
                  (word === "Drifted" && rows[i].rechecked)
                    ? "neutral"
                    : {
                        Clean: "ok",
                        Drifted: "warn",
                        Failed: "bad",
                        "In progress": "busy",
                        Completed: "done",
                        Skipped: "neutral",
                        Unknown: "neutral",
                      }[word]
                }
              />
            ))}
          </span>
        </button>
      </h3>
      <ul className="leaves" id={id} hidden={!open}>
        {rows.map((row) => (
          <Leaf key={row.key} row={row} now={now} />
        ))}
      </ul>
    </section>
  );
}
export function RunMap({ rows, now }: { rows: Row[]; now?: number }) {
  const tree = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const el = tree.current!;
    const observer = new ResizeObserver(() => drawMap(el));
    el.querySelectorAll(".branch,.leaf,.repo-node,.leaf-line,.root-node").forEach((node) => observer.observe(node));
    observer.observe(el);
    drawMap(el);
    return () => observer.disconnect();
  }, [rows]);
  const groups = new Map<string, Row[]>();
  rows.forEach((row) => {
    const repo = row.run.repo_name;
    if (!groups.has(repo)) groups.set(repo, []);
    groups.get(repo)!.push(row);
  });
  const n = rows.filter(needsAttention).length;
  return (
    <section className="tree" aria-label="Run history by repository" ref={tree}>
      <svg className="wires" aria-hidden="true" />
      <div className="tree-head">
        <h2 className="root-node">
          <Icon name="layers" size={20} />
          {rows.length} run{rows.length !== 1 ? "s" : ""} · {groups.size} repo{groups.size !== 1 ? "s" : ""}
        </h2>
        <div className="legend">
          <span>Repository</span>
          <span>Run</span>
        </div>
        <span className="attention-count">
          {n} need{n === 1 ? "s" : ""} attention
        </span>
      </div>
      {[...groups].map(([repo, items]) => (
        <Branch key={repo} repo={repo} rows={items} now={now} />
      ))}
    </section>
  );
}

// Measure actual nodes on both sides of the mobile breakpoint and after disclosure.
function drawMap(tree: HTMLElement) {
  const svg = tree.querySelector("svg.wires")!;
  const paths: SVGPathElement[] = [];
  function path(d: string, kind: string) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", "path");
    node.setAttribute("class", kind);
    node.setAttribute("d", d);
    paths.push(node);
  }
  const { left, top } = svg.getBoundingClientRect();
  const box = (el: Element) => {
    const r = el.getBoundingClientRect();
    return {
      x: r.left - left,
      y: r.top - top + r.height / 2,
      right: r.right - left,
      bottom: r.bottom - top,
      width: r.width,
    };
  };
  const root = box(tree.querySelector(".root-node")!),
    groups = [...tree.querySelectorAll(".branch")];
  const repos = groups.map((group) => box(group.querySelector(".repo-node")!));
  const stacked = matchMedia("(max-width:679px)").matches;
  const bend = stacked ? 9 : 14;
  const branch = (x: number, p: ReturnType<typeof box>) => `M${x} ${p.y - bend}q0 ${bend} ${bend} ${bend}H${p.x}`;
  const stem = (x: number, y: number, nodes: ReturnType<typeof box>[]) =>
    `M${x} ${y}V${nodes.at(-1)!.y - bend}` + nodes.map((p) => branch(x, p)).join("");
  const x = root.x + Math.min(26, (repos[0].x - root.x) / 2);
  path(stem(x, root.bottom, repos), "trunk");
  groups.forEach((group, i) => {
    if (group.querySelector("ul")!.hidden) return;
    const repo = repos[i],
      leaves = [...group.querySelectorAll(".leaf")].map(box);
    const first = leaves[0];
    if (stacked) {
      path(stem(repo.x + (first.x - repo.x) / 2, repo.bottom, leaves), "twig");
      return;
    }
    const mid = (repo.right + first.x) / 2;
    const line = `M${repo.right} ${repo.y}C${mid} ${repo.y} ${mid} ${first.y} ${first.x} ${first.y}`;
    if (leaves.length === 1) {
      path(line, "twig");
      return;
    }
    // Fork off the repository's midpoint. The first row may be taller when open.
    const delta = first.y - repo.y;
    if (delta > bend * 2) {
      path(
        `M${repo.right} ${repo.y}H${mid - bend}q${bend} 0 ${bend} ${bend}` + stem(mid, repo.y + bend, leaves),
        "twig",
      );
    } else {
      path(
        line + `M${mid - bend} ${repo.y}q${bend} 0 ${bend} ${bend}` + stem(mid, repo.y + bend, leaves.slice(1)),
        "twig",
      );
    }
  });
  svg.replaceChildren(...paths);
}
