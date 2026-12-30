// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { Link } from "@tanstack/react-router";
import { useActivity } from "./registry";
import { RunMap } from "./RunMap";

export function NotFoundProcedure() {
  return (
    <main className="frame">
      <h1>Page not found</h1>
      <Link to="/" className="link">
        ← Back to Runs
      </Link>
    </main>
  );
}

export function PipelinesPage() {
  const { rows, query, now, pending, folderError } = useActivity();
  const incomplete = pending || !!folderError;
  const pipelines = rows.filter((row) => row.run.pipeline).map((row) =>
    incomplete && row.result && !row.historical ? { ...row, recencyUnknown: true } : row,
  );
  return (
    <main className="frame">
      <h1>Pipeline runs</h1>
      {query.isPending ? (
        <p role="status">Loading runs…</p>
      ) : query.error ? (
        <p role="alert">{query.error.message}</p>
      ) : pipelines.length ? (
        <>
          {folderError ? (
            <p role="alert" className="bad">Folder history incomplete. Use Refresh to reload folder results.</p>
          ) : pending && (
            <p role="status">Loading folder history…</p>
          )}
          <RunMap rows={pipelines} now={now} />
        </>
      ) : (
        <p>No pipeline runs in the loaded history.</p>
      )}
      {query.hasNextPage && (
        <button className="btn older" disabled={query.isFetching} onClick={() => void query.fetchNextPage()}>
          Load older runs
        </button>
      )}
    </main>
  );
}
