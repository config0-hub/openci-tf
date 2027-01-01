// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useLayoutEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearch } from "@tanstack/react-router";
import { isMutation, pullRequest, useActivity, type Row, type RunsSearch } from "./registry";
import { Age, Checks, Icon, listWord, Result, RunIcon, RunLink, Source, Status, utc, verb } from "./Activity";
import { needsAttention, openRow, RunMap } from "./RunMap";
import { retreatCursor } from "./Pagination";

const limit = 10;
type Filter = [string, string, (row: Row) => boolean];
const runFilters: Filter[] = [
  ["all", "All runs", () => true],
  ["attention", "Needs attention", needsAttention],
  ["failed", "Failed", (row) => row.execution === "Failed"],
  ["busy", "In progress", (row) => row.execution === "In progress"],
];
// Offered only when the API lists these runs, so that zero never stands for "not shown to you".
const mutationFilter: Filter = ["mutations", "Apply and destroy", ({ run }) => isMutation(run)];
const driftFilters: Filter[] = [
  ["all", "All targets", () => true],
  ["drifted", "Drifted", (row) => row.result === "Drifted"],
  ["unknown", "Unknown", (row) => row.result === "Unknown"],
  ["clean", "Clean", (row) => row.result === "Clean"],
];
function Tabs({
  groups,
  active,
  rows,
  choose,
  drift,
}: {
  groups: Filter[];
  active: string;
  rows: Row[];
  choose: (key: string) => void;
  drift: boolean;
}) {
  const rail = useRef<HTMLDivElement>(null);
  const [edges, set] = useState([false, false]);
  useLayoutEffect(() => {
    const el = rail.current!;
    const update = () => set([el.scrollLeft > 1, el.scrollWidth - el.clientWidth - el.scrollLeft > 1]);
    el.addEventListener("scroll", update);
    const observer = new ResizeObserver(update);
    observer.observe(el);
    const button = el.querySelector<HTMLElement>("[aria-pressed=true]")!;
    if (
      button.offsetLeft + button.offsetWidth > el.clientWidth + el.scrollLeft - 42 ||
      button.offsetLeft < el.scrollLeft + 42
    )
      el.scrollLeft = button.offsetLeft - 48;
    update();
    return () => {
      el.removeEventListener("scroll", update);
      observer.disconnect();
    };
  }, [active, rows.length, drift]);
  return (
    <div className="quick-nav">
      <button
        className="shift before"
        hidden={!edges[0]}
        aria-label="Show earlier filters"
        onClick={() => rail.current!.scrollBy(-180, 0)}
      >
        <Icon name="chevron-left" />
      </button>
      <div className={"tabs " + (drift ? "drift" : "runs")} ref={rail} role="group" aria-label="Quick filters">
        {groups.map(([key, name, test]) => (
          <button key={key} data-group={key} aria-pressed={active === key} onClick={() => choose(key)}>
            {key !== "all" && <i />}
            {name}
            <span>{rows.filter(test).length}</span>
          </button>
        ))}
      </div>
      <button
        className="shift after"
        hidden={!edges[1]}
        aria-label="Show more filters"
        onClick={() => rail.current!.scrollBy(180, 0)}
      >
        <Icon name="chevron-right" />
      </button>
    </div>
  );
}
function tableRow(row: Row, now?: number) {
  const { run, checks } = row;
  return (
    <tr key={row.key} onClick={openRow}>
      {!checks && (
        <td className="run">
          <div>
            <RunIcon run={run} />
            <RunLink row={row}>{verb(run)}</RunLink>
          </div>
          <small className="mono">{run.run_id}</small>
        </td>
      )}
      <td className="target">
        <strong>{checks ? <RunLink row={row}>{row.target}</RunLink> : row.target}</strong>
        <small>{run.repo_name}</small>
        {checks && (
          <small>
            {run.trigger_id} · {row.folders[0].account_id}
          </small>
        )}
      </td>
      <td className="out">
        <Result row={row} />
      </td>
      <td className="exec">
        <Status label={row.execution}>{listWord(run, row.execution)}</Status>
      </td>
      {checks && (
        <td className="trend">
          <Checks checks={checks} />
        </td>
      )}
      <td className="source">
        <div>
          <Source run={run} />
        </div>
        <small>
          <Icon name="git-commit-horizontal" size={15} />
          <span className="mono" title={run.commit_hash}>
            {run.commit_hash.slice(0, 7)}
          </span>
        </small>
      </td>
      <td className="time" title={utc(run.created_at)}>
        <Age run={run} now={now} />
      </td>
      <td className="go">
        <Icon name="chevron-right" />
      </td>
    </tr>
  );
}
export function RunsIndex() {
  const search = useSearch({ from: "/" });
  const navigate = useNavigate({ from: "/" });
  const { rows, latest, pending, folderError, unresolved, query, now, mutationsListed } = useActivity();
  const drift = search.view === "drift";
  const map = !drift && search.layout !== "list";
  const [open, setOpen] = useState(false);
  const groups = drift ? driftFilters : mutationsListed ? [...runFilters, mutationFilter] : runFilters;
  const [group, label, match] = groups.find(([key]) => key === search.group) ?? groups[0];
  const order = search.order ?? "time-desc";
  const terms = (search.q ?? "").trim().toLowerCase().split(/\s+/);
  const source = drift ? (pending || folderError || query.error || search.cursor ? [] : latest) : rows;
  const matches = ({ run, target, folders, result, execution }: Row) => {
    if (
      (search.repository && run.repo_name !== search.repository) ||
      (search.action && verb(run) !== search.action) ||
      (search.execution && execution !== search.execution)
    )
      return false;
    const pr = pullRequest(run);
    const text = [
      run.repo_name,
      run.run_id,
      run.trigger_id,
      run.commit_hash,
      pr ? "#" + pr.number : "",
      target,
      verb(run),
      execution,
      result,
      ...folders.flatMap((f) => [f.folder, f.account_id]),
    ]
      .join(" ")
      .toLowerCase();
    return terms.every((term) => text.includes(term));
  };
  const base = source.filter(matches);
  const filtered = base.filter(match);
  if (order === "time-asc") filtered.reverse();
  if (order.startsWith("target"))
    filtered.sort((a, b) => a.target.localeCompare(b.target) * (order === "target-asc" ? 1 : -1));
  const total = filtered.length;
  const pages = Math.ceil(total / limit);
  const page = Math.max(1, Math.min(search.page ?? 1, pages));
  const start = (page - 1) * limit;
  const items = filtered.slice(start, start + limit);
  const unit = drift ? "target" : "run";
  const count =
    (pages > 1 ? `${start + 1}–${start + items.length} of ` : "") +
    total +
    " " +
    unit +
    (total === 1 ? "" : "s") +
    (query.hasNextPage ? " loaded" : "");
  function update(change: RunsSearch, replace = false) {
    void navigate({ search: { ...search, page: undefined, ...change }, replace, resetScroll: false });
  }
  const clear = () => void navigate({ search: { view: search.view, layout: search.layout } });
  const filteredBy = [search.repo, search.trigger_id, search.action, search.execution].filter(Boolean);
  const sort = (mobile = false) => (
    <select
      aria-label={mobile ? "Sort results" : "Sort runs"}
      id={mobile ? "ordering" : "maporder"}
      value={order}
      onChange={(e) => update({ order: e.target.value })}
    >
      <option value="time-desc">Newest first</option>
      <option value="time-asc">Oldest first</option>
      <option value="target-asc">Target A–Z</option>
      <option value="target-desc">Target Z–A</option>
    </select>
  );
  function heading(name: string, key: string) {
    const sorted = order.startsWith(key);
    const asc = order.endsWith("asc");
    return (
      <th aria-sort={sorted ? (asc ? "ascending" : "descending") : "none"}>
        <button onClick={() => update({ order: key + (sorted && asc ? "-desc" : "-asc") })}>
          {name}
          <Icon name={sorted ? (asc ? "arrow-up" : "arrow-down") : "arrow-up-down"} size={14} />
        </button>
      </th>
    );
  }
  const options = (values: string[], selected?: string) =>
    Array.from(new Set(selected ? [...values, selected] : values))
      .sort()
      .map((v) => <option key={v}>{v}</option>);
  function go(n: number) {
    update({ page: n });
    window.scrollTo(0, 0);
  }
  return (
    <main className="frame list">
      <div className="titlebar">
        <div className="heading">
          <h1>{drift ? "Drift" : "Runs"}</h1>
          {drift && <span className="subhead">Latest check per folder and account</span>}
        </div>
        {!drift && (
          <div className="layout" role="group" aria-label="Runs view">
            {(["list", "map"] as const).map((view) => (
              <button
                key={view}
                aria-pressed={view === "map" ? map : !map}
                onClick={() => update({ layout: view === "list" ? "list" : undefined, page: search.page })}
              >
                <Icon name={view} size={17} />
                {view === "list" ? "List" : "Map"}
              </button>
            ))}
          </div>
        )}
      </div>
      <div className="toolbar">
        <Tabs groups={groups} active={group} rows={base} choose={(group) => update({ group })} drift={drift} />
        <div className="controls">
          <div className="search">
            <Icon name="search" />
            <input
              type="search"
              aria-label={drift ? "Search drift" : "Search runs"}
              id="search"
              placeholder="Search target, PR, commit or run ID"
              value={search.q ?? ""}
              onChange={(e) => update({ q: e.target.value || undefined }, true)}
            />
            <kbd>/</kbd>
          </div>
          <label className="btn repo">
            <Icon name="github" />
            <select
              aria-label="Repository"
              value={search.repository ?? ""}
              onChange={(e) => update({ repository: e.target.value || undefined })}
            >
              <option value="">All repositories</option>
              {options(rows.map((r) => r.run.repo_name), search.repository)}
            </select>
            <Icon name="chevron-down" size={14} />
          </label>
          <button
            className="btn filter"
            aria-expanded={open}
            aria-controls="filters"
            onClick={() => setOpen(!open)}
          >
            <Icon name="list-filter" size={17} />
            Filters<span id="fcount">{filteredBy.length || null}</span>
          </button>
          {map && sort()}
          <span id="count" role="status">
            {count}
          </span>
        </div>
      </div>
      <form
        className="filters"
        id="filters"
        hidden={!open}
        key={JSON.stringify([search.repo, search.trigger_id])}
        onSubmit={(e) => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          update({
            repo: String(data.get("repo")).trim() || undefined,
            trigger_id: String(data.get("trigger_id")).trim() || undefined,
            cursor: undefined,
            history: undefined,
            repository: undefined,
          });
        }}
      >
        <label className="mobileorder">Sort by{sort(true)}</label>
        {!drift && (
          <label>
            Run type
            <select value={search.action ?? ""} onChange={(e) => update({ action: e.target.value || undefined })}>
              <option value="">All</option>
              {options(source.map((r) => verb(r.run)), search.action)}
            </select>
          </label>
        )}
        <label>
          Execution
          <select
            value={search.execution ?? ""}
            onChange={(e) => update({ execution: e.target.value || undefined })}
          >
            <option value="">All</option>
            {options((drift ? [...source, ...unresolved] : source).map((r) => r.execution), search.execution)}
          </select>
        </label>
        <label>
          Trigger ID
          <input name="trigger_id" defaultValue={search.trigger_id} />
        </label>
        <label>
          Repo contains
          <input name="repo" defaultValue={search.repo} />
        </label>
        <button className="btn" type="submit">
          Apply scope
        </button>
      </form>
      <div id="active">
        {(group !== "all" || filteredBy.length > 0 || search.q || search.repository) && (
          <>
            {group !== "all" && (
              <button className="filtertag" onClick={() => update({ group: undefined })}>
                {label}
                <Icon name="x" size={13} />
              </button>
            )}
            {filteredBy.map((v, i) => (
              <span key={i} className="filtertag">
                {v}
              </span>
            ))}
            <button className="link" onClick={clear}>
              Clear all
            </button>
          </>
        )}
      </div>
      {!drift && mutationsListed === false && (
        <p className="muted">Apply and destroy runs are not listed here. Your access does not include their history.</p>
      )}
      {search.cursor && (
        <Link className="link" to="/" search={{ ...search, ...retreatCursor(search) }}>
          ← Newer runs
        </Link>
      )}
      {folderError && (
        <p role="alert" className="bad">
          Folder history incomplete. {folderError.message}
        </p>
      )}
      {drift &&
        !pending &&
        unresolved.filter(matches).map(({ run, execution }) => (
          <Link className="link" key={run.run_id} to="/runs/$runId" params={{ runId: run.run_id }} search={search}>
            {run.repo_name} · {run.run_id} · {execution} · Folder unavailable
          </Link>
        ))}
      {query.error && (
        <section className="abnormal-block" role="alert">
          <h2>Could not refresh the registry</h2>
          <pre>{query.error.message}</pre>
          <button className="btn" onClick={() => void query.refetch()}>
            Retry
          </button>
        </section>
      )}
      <div id="results">
        {query.isPending || (drift && pending) ? (
          <p role="status">Loading checks…</p>
        ) : drift && search.cursor ? (
          <Link to="/" search={{ view: "drift" }} className="link">
            Return to the newest checks.
          </Link>
        ) : drift && (folderError || query.error) ? (
          <p>Latest checks unavailable. Refresh to retry.</p>
        ) : items.length ? (
          <div className={map ? "map-results" : "panel registry"}>
            {map ? (
              <RunMap rows={items} now={now} />
            ) : (
              <table
                className={drift ? "drift" : "runs"}
                aria-label={drift ? "Latest drift checks" : "Run history"}
              >
                <thead>
                  <tr>
                    {!drift && <th>Run</th>}
                    {heading("Target", "target")}
                    <th>{drift ? "Drift status" : "Result"}</th>
                    <th>Execution</th>
                    {drift && (
                      <th className="checks-head">
                        <span className="sr check-label">Recent checks</span>
                        <span className="sequence">
                          Older <Icon name="arrow-right" size={14} /> <strong>Latest</strong>
                        </span>
                      </th>
                    )}
                    <th>Source</th>
                    {heading(drift ? "Checked" : "Started", "time")}
                    <th aria-label="Details" />
                  </tr>
                </thead>
                <tbody>{items.map((row) => tableRow(row, now))}</tbody>
              </table>
            )}
            <div className="foot">
              <span>{count}</span>
              {pages > 1 && (
                <div className="pages">
                  <button
                    className="iconbtn"
                    aria-label="Previous page"
                    disabled={page === 1}
                    onClick={() => go(page - 1)}
                  >
                    <Icon name="chevron-left" />
                  </button>
                  {Array.from({ length: pages }, (_, i) => i + 1)
                    .filter((n) => Math.abs(n - page) < 3 || n === 1 || n === pages)
                    .map((n) => (
                      <button
                        key={n}
                        className="iconbtn"
                        aria-label={"Page " + n}
                        aria-current={page === n ? "page" : undefined}
                        onClick={() => go(n)}
                      >
                        {n}
                      </button>
                    ))}
                  <button
                    className="iconbtn"
                    aria-label="Next page"
                    disabled={page === pages}
                    onClick={() => go(page + 1)}
                  >
                    <Icon name="chevron-right" />
                  </button>
                </div>
              )}
              {now !== undefined && (
                <span className="stamp">
                  <Icon name="clock-3" size={14} />
                  {utc(now / 1000)}
                </span>
              )}
            </div>
          </div>
        ) : (
          !query.error && (
            <div className="panel empty">
              <Icon name="search" size={28} />
              <h2>No matching {unit}s</h2>
              <button className="btn primary" onClick={clear}>
                Clear search and filters
              </button>
            </div>
          )
        )}
      </div>
      {query.hasNextPage && (
        <button className="btn older" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
          Load older runs and checks
        </button>
      )}
    </main>
  );
}
