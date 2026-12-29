// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useNavigate, useRouterState, useSearch } from "@tanstack/react-router";
import { AuthGate } from "./AuthGate";
import { TOKEN_CHANGED, TOKEN_KEY } from "./api";
import { Icon, Brand } from "./Activity";
import { RegistryContext, useRegistry } from "./registry";

const pages = [
  ["/runs/new", "New run", "plus"],
  ["/pipelines", "Pipelines", "workflow"],
  ["/repos", "Repositories", "folder"],
  ["/accounts", "Accounts", "user"],
  ["/locks", "Locks", "database"],
  ["/gates", "Gates", "shield-check"],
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
  const [section, set] = useState("Menu");
  const title = pages.find(([url]) => url === path)?.[1] ?? (detail ? "Run detail" : drift ? "Drift" : "Runs");
  function show(name: string) {
    set(name);
    dialog.current?.showModal();
  }
  const { repo, trigger_id, layout } = search;
  function signOut() {
    client.clear();
    sessionStorage.removeItem(TOKEN_KEY);
    window.dispatchEvent(new Event(TOKEN_CHANGED));
  }
  useEffect(() => {
    document.title = title + " · OpenCI Terraform";
    dialog.current?.close();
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
      if (event.key === "?") show("Keyboard shortcuts");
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
  const menu = (
    <>
      {pages.map(([to, label, icon]) => (
        <Link key={to} to={to} onClick={() => dialog.current?.close()}>
          <Icon name={icon} />
          {label}
        </Link>
      ))}
      {["PR guide", "Keyboard shortcuts"].map((label, i) => (
        <button key={label} onClick={() => show(label)}>
          <Icon name={i ? "keyboard" : "book-open"} />
          {label}
        </button>
      ))}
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
              <h2>Activity</h2>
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
                Drift
                {activity &&
                  !search.cursor &&
                  query.data &&
                  !registry.pending &&
                  !registry.folderError &&
                  !query.error && (
                    <span className="nav-count">
                      {registry.latest.length}
                      {suffix}
                    </span>
                  )}
              </Link>
            </nav>
            <div className="resources">
              <h2>Console</h2>
              {menu}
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
      <dialog ref={dialog} aria-labelledby="dialogTitle">
        <div className="sectionhead">
          <h2 id="dialogTitle">{section}</h2>
          <button className="iconbtn" aria-label="Close" onClick={() => dialog.current?.close()}>
            <Icon name="x" />
          </button>
        </div>
        <div className="dialog-body">
          {section === "Menu" ? (
            menu
          ) : section === "PR guide" ? (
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
            </>
          ) : (
            <>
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
            </>
          )}
        </div>
      </dialog>
    </RegistryContext.Provider>
  );
}
