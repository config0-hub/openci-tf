// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Brand } from "./Activity";
import { ApiError, probeAuthorization, TOKEN_CHANGED, TOKEN_KEY, TOKEN_REJECTED } from "./api";

export function AuthGate({ children, theme }: { children: ReactNode; theme: ReactNode }) {
  const queryClient = useQueryClient();
  const [token, setToken] = useState(() => sessionStorage.getItem(TOKEN_KEY) ?? "");
  const [tokenGeneration, setTokenGeneration] = useState(0);
  const [rejected, setRejected] = useState(false);
  const tokenInput = useRef<HTMLInputElement>(null);
  const tokenRef = useRef(token);
  const authorization = useQuery({
    queryKey: ["authorization-probe", tokenGeneration],
    queryFn: probeAuthorization,
    enabled: Boolean(token),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  });

  useEffect(() => {
    const update = () => {
      const next = sessionStorage.getItem(TOKEN_KEY) ?? "";
      if (next === tokenRef.current) return;
      queryClient.clear();
      tokenRef.current = next;
      setToken(next);
      setTokenGeneration((generation) => generation + 1);
    };
    const reject = () => {
      queryClient.clear();
      setRejected(true);
    };
    window.addEventListener(TOKEN_CHANGED, update);
    window.addEventListener(TOKEN_REJECTED, reject);
    return () => {
      window.removeEventListener(TOKEN_CHANGED, update);
      window.removeEventListener(TOKEN_REJECTED, reject);
    };
  }, [queryClient]);

  useEffect(() => {
    if (rejected) tokenInput.current?.focus();
  }, [rejected]);

  function clearToken() {
    queryClient.clear();
    sessionStorage.removeItem(TOKEN_KEY);
    tokenRef.current = "";
    setToken("");
    setTokenGeneration((generation) => generation + 1);
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    const next = String(data.get("token") ?? "");
    if (!next) return;
    queryClient.clear();
    setRejected(false);
    sessionStorage.setItem(TOKEN_KEY, next);
    tokenRef.current = next;
    setToken(next);
    setTokenGeneration((generation) => generation + 1);
  }

  if (token && authorization.isSuccess) return children;

  if (token) {
    return (
      <main className="auth-procedure">
        <article className="auth-page" aria-labelledby="auth-title">
          <header className="titlebar">
            <Brand />
            {theme}
          </header>
          <h1 id="auth-title">Verifying access</h1>
          {authorization.isError ? (
            <section className="abnormal-block auth-rejection" role="alert">
              <h2>Could not verify access</h2>
              <pre>
                {authorization.error instanceof ApiError
                  ? `HTTP ${authorization.error.status}\n${authorization.error.message}`
                  : authorization.error.message}
              </pre>
              <div className="auth-probe-actions">
                <button type="button" onClick={() => void authorization.refetch()}>
                  Retry
                </button>
                <button type="button" onClick={clearToken}>
                  Clear token
                </button>
              </div>
            </section>
          ) : (
            <div className="detail-loading" role="status" aria-live="polite">
              <span aria-hidden="true" />
              Checking the run registry…
            </div>
          )}
        </article>
      </main>
    );
  }

  return (
    <main className="auth-procedure">
      <article className="auth-page" aria-labelledby="auth-title">
        <header className="titlebar">
          <Brand />
          {theme}
        </header>
        <h1 id="auth-title">Sign in to Terraform</h1>

        <p id="auth-guidance" className="fixed-measure auth-guidance">
          Enter the shared console token. It stays in this browser tab.
        </p>

        {rejected && (
          <section id="auth-rejection" className="abnormal-block auth-rejection" role="alert">
            <h2>Token rejected</h2>
            <p>Check the console token and try again.</p>
          </section>
        )}

        <form onSubmit={submit} className="memory-item auth-form" aria-label="Console token challenge">
          <label htmlFor="console-token">Console token</label>
          <input
            ref={tokenInput}
            id="console-token"
            name="token"
            type="password"
            autoComplete="off"
            required
            aria-invalid={rejected || undefined}
            aria-describedby={rejected ? "auth-rejection" : "auth-guidance"}
          />
          <button type="submit">Sign in</button>
        </form>
      </article>
    </main>
  );
}
