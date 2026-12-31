// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useNavigate, useRouterState, useSearch } from "@tanstack/react-router";
import { AuthGate } from "./AuthGate";
import { TOKEN_CHANGED, TOKEN_KEY } from "./api";
import { Icon, Brand } from "./Activity";
import { RegistryContext, useRegistry, type Row } from "./registry";

const pages = [
  ["/runs/new", "New run", "plus"],
  ["/pipelines", "Pipelines", "workflow"],
  ["/repos", "Repositories", "folder"],
  ["/accounts", "Accounts", "user"],
  ["/locks", "Active locks", "database"],
  ["/gates", "Apply and destroy settings", "shield-check"],
] as const;
function Theme() {
  const [light, set] = useState(() => localStorage.getItem("theme") === "light");
  useEffect(() => {
    document.documentElement.dataset.theme = light ? "light" : "dark";
    localStorage.setItem("theme", light ? "light" : "dark");
  }, [light]);
  return (
    <button
      className="iconbtn theme"
      aria-label={light ? "Switch to dark mode" : "Switch to light mode"}
      onClick={() => set(!light)}
    >
      <Icon name={light ? "moon" : "sun"} size={18} />
    </button>
  );
}
export function AppShell() {
  return (
    <AuthGate theme={<Theme />}>
      <Console />
    </AuthGate>
  );
}
export function DriftCount({ latest, more }: { latest: Row[]; more: boolean }) {
  const drifted = latest.filter((row) => row.result === "Drifted").length;
  const unknown = latest.filter((row) => row.result === "Unknown").length;
  const scope =
    `${drifted} drifted target${drifted === 1 ? "" : "s"} in loaded checks` +
    (unknown ? `, ${unknown} unknown` : "") +
    (more ? ". Older checks not loaded." : ".");
  return (
    <span className="nav-count" title={scope}>
      <span aria-hidden="true">
        {drifted}
        {more && "+"} drifted
      </span>
      <span className="sr">{scope}</span>
    </span>
  );
}
function Console() {
  const path = useRouterState({ select: (s) => s.location.pathname });
  const search = useSearch({ strict: false });
  const detail = path.startsWith("/runs/") && path !== "/runs/new";
  const activity = path === "/" || detail;
  const drift = activity && search.view === "drift";
  const registry = useRegistry(search, activity || path === "/pipelines");
  const { query } = registry;
  const navigate = useNavigate();
  const client = useQueryClient();
  const dialog = useRef<HTMLDialogElement>(null);
  const [section, show] = useState<"Menu" | "Help" | "Shortcuts" | null>(null);
  const secondary = pages.find(([url]) => url === path)?.[1];
  const title = secondary ?? (detail ? "Run detail" : drift ? "Drift" : "Runs");
  useLayoutEffect(() => {
    const modal = dialog.current;
    if (!modal) return;
    if (!section) {
      modal.close();
      return;
    }
    if (!modal.open) modal.showModal();
    if (section === "Shortcuts") {
      const summary = modal.querySelector("summary");
      summary?.focus();
      summary?.scrollIntoView({ block: "start" });
    } else {
      modal.scrollTop = 0;
      modal.querySelector("button")?.focus();
    }
  }, [section]);
  const { repo, trigger_id, layout } = search;
  function signOut() {
    client.clear();
    sessionStorage.removeItem(TOKEN_KEY);
    window.dispatchEvent(new Event(TOKEN_CHANGED));
  }
  useEffect(() => {
    document.title = title + " · OpenCI Terraform";
    show(null);
    window.scrollTo(0, 0);
  }, [path, title]);
  useEffect(() => {
    function key(event: KeyboardEvent) {
      if (dialog.current?.open || event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.target instanceof HTMLElement && event.target.matches("input,textarea,select")) {
        if (event.key === "Escape") {
          event.preventDefault();
          event.target.blur();
        }
        return;
      }
      if (event.key === "?") show("Shortcuts");
      if (event.key === "Escape" && detail) void navigate({ to: "/", search });
      if (path !== "/") return;
      if (event.key === "/") {
        event.preventDefault();
        document.querySelector<HTMLInputElement>("#search")?.focus();
      }
      if (event.key === "ArrowUp" || event.key === "ArrowDown") {
        event.preventDefault();
        const links = Array.from(document.querySelectorAll<HTMLAnchorElement>("#results .open")).filter(
          (a) => a.offsetWidth,
        );
        const i = links.findIndex((a) => a === document.activeElement);
        links[Math.max(0, Math.min(links.length - 1, i + (event.key === "ArrowDown" ? 1 : -1)))]?.focus();
      }
    }
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [path, detail, navigate, search]);
  const links = pages.map(([to, label, icon]) => (
    <Link key={to} to={to} onClick={() => show(null)}>
      <Icon name={icon} />
      {label}
    </Link>
  ));
  const utilities = (
    <>
      <button onClick={() => show("Help")}>
        <Icon name="book-open" />
        Help
      </button>
      <button onClick={signOut}>
        <Icon name="x" />
        Sign out
      </button>
    </>
  );
  const suffix = query.hasNextPage ? "+" : "";
  return (
    <RegistryContext.Provider value={registry}>
      <a href="#content" className="skip">
        Skip to content
      </a>
      <header id="mast">
        <div className="mast">
          <div className="rail">
            <Brand />
            <div className="product">
              <span className="native tf">
                <Icon name="tf" />
              </span>
              <span className="product-name">
                Terraform<small>openci-tf</small>
              </span>
            </div>
            <nav aria-label="Activity">
              <Link
                to="/"
                search={{ repo, trigger_id, layout }}
                activeOptions={{ includeSearch: true, exact: true }}
                activeProps={{ "aria-current": activity && !drift ? "page" : undefined }}
                aria-current={activity && !drift ? "page" : undefined}
              >
                <Icon name="circle-play" size={18} />
                Runs
                {activity && query.data && (
                  <span className="nav-count">
                    {registry.rows.length}
                    {suffix}
                  </span>
                )}
              </Link>
              <Link
                to="/"
                search={{ repo, trigger_id, layout, view: "drift" }}
                aria-current={drift ? "page" : undefined}
              >
                <Icon name="radar" size={18} />
                <span>
                  Drift<small>Loaded runs</small>
                </span>
                {activity &&
                  !search.cursor &&
                  query.data &&
                  !registry.pending &&
                  !registry.folderError &&
                  !query.error && <DriftCount latest={registry.latest} more={query.hasNextPage} />}
              </Link>
            </nav>
            <div className="resources">
              <details>
                <summary>
                  <Icon name="chevron-down" />
                  <span>More{secondary && <small>{secondary}</small>}</span>
                </summary>
                {links}
              </details>
              {utilities}
            </div>
          </div>
          <div className="tools">
            <div className="path">{title}</div>
            <button
              className="quiet sample"
              aria-label="Refresh status"
              disabled={query.isFetching}
              onClick={() =>
                void client.invalidateQueries({
                  predicate: (q) => q.queryKey[0] !== "authorization-probe" && q.queryKey[0] !== "run-manifest",
                })
              }
            >
              <Icon name="refresh-cw" size={15} />
              <span>
                {query.isFetching ? "Refreshing…" : "Refresh"}
                {activity && query.dataUpdatedAt > 0 && (
                  <span className="day"> · {new Date(query.dataUpdatedAt).toISOString().slice(11, 19)} UTC</span>
                )}
              </span>
            </button>
            <button className="iconbtn guide" onClick={() => show("Menu")} aria-label="Menu">
              <Icon name="menu" size={20} />
            </button>
            <Theme />
          </div>
        </div>
      </header>
      <div id="content" tabIndex={-1}>
        <Outlet />
      </div>
      <dialog ref={dialog} aria-labelledby="dialogTitle" onCancel={() => show(null)}>
        <div className="sectionhead">
          <h2 id="dialogTitle">{section === "Menu" ? "Menu" : "Help"}</h2>
          <button className="iconbtn" aria-label="Close" onClick={() => show(null)}>
            <Icon name="x" />
          </button>
        </div>
        <div className="dialog-body">
          {section === "Menu" ? (
            <>
              {links}
              {utilities}
            </>
          ) : section && (
            <HelpGuide shortcuts={section === "Shortcuts"} />
          )}
        </div>
      </dialog>
    </RegistryContext.Provider>
  );
}

export function HelpGuide({ shortcuts }: { shortcuts: boolean }) {
  return (
    <>
      <p>On a registered GitHub pull request, comment with a command for the pinned commit.</p>
      <code>tf plan &lt;folder-or-csv&gt;</code>
      <code>tf plan pipeline &lt;name&gt;</code>
      <code>tf drift pipeline &lt;name&gt;</code>
      <code>tf report</code>
      <p>
        Review the plan and checks on GitHub. Apply and destroy require a separate request and confirmation
        there.
      </p>
      <details open={shortcuts} onToggle={({ currentTarget }) => {
        if (currentTarget.open) currentTarget.scrollIntoView({ block: "nearest" });
      }}>
        <summary>
          Keyboard shortcuts
          <Icon name="chevron-down" />
        </summary>
        <p>
          <kbd>/</kbd> Search runs or drift
        </p>
        <p>
          <kbd>↑</kbd> <kbd>↓</kbd> Move between rows
        </p>
        <p>
          <kbd>Enter</kbd> Open focused item
        </p>
        <p>
          <kbd>Esc</kbd> Close or return to results
        </p>
        <p>
          <kbd>?</kbd> Show shortcuts
        </p>
      </details>
    </>
  );
}
