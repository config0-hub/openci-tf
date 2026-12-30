// SPDX-FileCopyrightText: 2026 Config0, Inc.
// SPDX-License-Identifier: AGPL-3.0-or-later
import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { ApiError, createRun } from "./api";
import type { FolderMode, SafeRunAction } from "./types";

const safeActions: SafeRunAction[] = ["plan", "drift", "report"];
const pinnedSha = /^[0-9a-fA-F]{40}$/;

function foldersFrom(value: string): string[] {
  return [...new Set(value.split("\n").map((folder) => folder.trim()).filter(Boolean))];
}

export function RunSubmissionError({ error }: { error: Error }) {
  const alert = useRef<HTMLElement>(null);
  useEffect(() => {
    alert.current?.scrollIntoView({ block: "nearest" });
  }, [error]);
  const status = error instanceof ApiError ? error.status : undefined;
  const rejected = status === 400 || status === 403 || status === 409;
  let guidance = "Retry the original request unchanged with the same idempotency key to avoid starting a duplicate run.";
  if (status === 409) {
    guidance = error.message.includes("idempotency key reused with different request payload")
      ? "Another request already used this key. Enter an unused idempotency key for the new request."
      : "Resolve the conflict before submitting again.";
  } else if (status === 400) {
    guidance = error.message.includes("idempotency_key is invalid")
      ? "Use 8 to 128 characters for the idempotency key. Only letters A to Z (either case), digits, periods, underscores, equals signs and hyphens are allowed."
      : "Correct the invalid request details below and submit again.";
  } else if (status === 403) {
    guidance = "Check that the console role can request this action for the selected trigger.";
  }
  return (
    <section ref={alert} id="procedure-http-error" className="abnormal-block form-abnormal" role="alert">
      <h2>{rejected ? "Run not accepted" : "Run submission unconfirmed"}</h2>
      <p>{guidance}</p>
      <pre>{error.message}</pre>
    </section>
  );
}

export function NewRun() {
  const navigate = useNavigate({ from: "/runs/new" });
  const queryClient = useQueryClient();
  const [triggerId, setTriggerId] = useState("");
  const [commitHash, setCommitHash] = useState("");
  const [action, setAction] = useState<SafeRunAction>("plan");
  const [folderMode, setFolderMode] = useState<FolderMode>("all");
  const [folderText, setFolderText] = useState("");
  const [idempotencyKey, setIdempotencyKey] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const folders = useMemo(() => foldersFrom(folderText), [folderText]);
  const checks = [
    { key: "trigger", valid: triggerId.trim().length > 0, text: "TRIGGER ID FILED" },
    { key: "sha", valid: pinnedSha.test(commitHash.trim()), text: "PINNED SHA · EXACTLY 40 HEX CHARACTERS" },
    { key: "verb", valid: safeActions.includes(action), text: "SAFE VERB · PLAN / DRIFT / REPORT" },
    { key: "folders", valid: folderMode === "all" || folders.length > 0, text: folderMode === "all" ? "FOLDER SCOPE · ALL" : "FOLDER SCOPE · EXPLICIT LIST FILED" },
    { key: "idempotency", valid: idempotencyKey.trim().length >= 8, text: "IDEMPOTENCY KEY · 8 OR MORE CHARACTERS" },
  ];
  const ready = checks.every((check) => check.valid);

  const mutation = useMutation({
    mutationFn: createRun,
    onSuccess: async ({ run_id }) => {
      await queryClient.invalidateQueries({ queryKey: ["runs"] });
      queryClient.removeQueries({ queryKey: ["run-detail", run_id] });
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitted(true);
    mutation.reset();
    if (!ready) return;
    mutation.mutate(
      {
        trigger_id: triggerId.trim(),
        commit_hash: commitHash.trim().toLocaleLowerCase(),
        action,
        folder_mode: folderMode,
        folders: folderMode === "explicit" ? folders : [],
        idempotency_key: idempotencyKey.trim(),
        notification_target: { type: "registry" },
      },
      // The per-submission callback stops observing when the operator leaves the form.
      { onSuccess: ({ run_id }) => void navigate({ to: "/runs/$runId", params: { runId: run_id } }) },
    );
  }

  return (
    <main className="procedure-page new-run-page">
      <Link to="/" className="back-link">← Back to Runs</Link>
      <header className="page-heading">
        <div>
          <div className="procedure-code">Terraform</div>
          <h1>New run</h1>
        </div>
        <div className="retention-stamp">Read only</div>
      </header>

      <form
        className="procedure-form"
        onSubmit={submit}
        noValidate
        aria-label="File a safe run procedure"
        aria-describedby={submitted && !ready
          ? "procedure-validation-error"
          : mutation.isError ? "procedure-http-error" : undefined}
      >
        <div className="form-instruction memory-item">
          <strong>Plan, drift or report on a pinned commit.</strong>
          <span>Apply and destroy stay on GitHub.</span>
        </div>

        <section className="form-section" aria-labelledby="run-identity-heading">
          <h2 id="run-identity-heading">Run identity</h2>
          <div className="field-grid">
            <label>
              <span>TRIGGER ID</span>
              <input
                name="trigger_id"
                value={triggerId}
                onChange={(event) => setTriggerId(event.target.value)}
                placeholder="Registered trigger ID"
                required
                aria-invalid={submitted && !checks[0].valid || undefined}
                aria-describedby={submitted && !checks[0].valid ? "procedure-validation-error" : undefined}
              />
            </label>
            <label>
              <span>PINNED 40-CHAR SHA</span>
              <input
                name="commit_hash"
                value={commitHash}
                onChange={(event) => setCommitHash(event.target.value)}
                placeholder="Full commit SHA"
                inputMode="text"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                minLength={40}
                maxLength={40}
                required
                aria-invalid={submitted && !checks[1].valid || undefined}
                aria-describedby={submitted && !checks[1].valid ? "procedure-validation-error" : undefined}
              />
            </label>
          </div>
        </section>

        <section className="form-section" aria-labelledby="run-command-heading">
          <h2 id="run-command-heading">Run type</h2>
          <fieldset className="procedure-fieldset">
            <legend>VERB</legend>
            <div className="choice-bank safe-verb-bank">
              {safeActions.map((safeAction) => (
                <label key={safeAction}>
                  <input
                    type="radio"
                    name="action"
                    value={safeAction}
                    checked={action === safeAction}
                    onChange={() => setAction(safeAction)}
                  />
                  <span><b aria-hidden="true">{action === safeAction ? "✓" : ""}</b>{safeAction.toLocaleUpperCase()}</span>
                </label>
              ))}
            </div>
          </fieldset>

          <fieldset className="procedure-fieldset">
            <legend>FOLDER MODE</legend>
            <div className="choice-bank">
              {(["all", "explicit"] as FolderMode[]).map((mode) => (
                <label key={mode}>
                  <input
                    type="radio"
                    name="folder_mode"
                    value={mode}
                    checked={folderMode === mode}
                    onChange={() => setFolderMode(mode)}
                  />
                  <span><b aria-hidden="true">{folderMode === mode ? "✓" : ""}</b>{mode.toLocaleUpperCase()}</span>
                </label>
              ))}
            </div>
          </fieldset>

          {folderMode === "explicit" && (
            <label className="folder-list-field">
              <span>EXPLICIT FOLDERS · ONE PATH PER LINE</span>
              <textarea
                name="folders"
                value={folderText}
                onChange={(event) => setFolderText(event.target.value)}
                placeholder="One folder per line"
                rows={5}
                required
                spellCheck={false}
                aria-invalid={submitted && !checks[3].valid || undefined}
                aria-describedby={submitted && !checks[3].valid ? "procedure-validation-error" : undefined}
              />
            </label>
          )}
        </section>

        <section className="form-section" aria-labelledby="run-filing-heading">
          <h2 id="run-filing-heading">Request details</h2>
          <label className="idempotency-field">
            <span>IDEMPOTENCY KEY</span>
            <input
              name="idempotency_key"
              value={idempotencyKey}
              onChange={(event) => setIdempotencyKey(event.target.value)}
              placeholder="Unique request key"
              minLength={8}
              required
              autoComplete="off"
              aria-invalid={submitted && !checks[4].valid || undefined}
              aria-describedby={submitted && !checks[4].valid ? "procedure-validation-error" : undefined}
            />
          </label>
          <div className="registry-target"><span>NOTIFICATION TARGET</span><strong>REGISTRY</strong></div>
        </section>

        <section className="validation-checklist" aria-label="Procedure validation checklist" aria-live="polite">
          <h2>Validation</h2>
          <ol>
            {checks.map((check) => (
              <li key={check.key} data-valid={check.valid || undefined}>
                <span aria-hidden="true">{check.valid ? "✓" : "□"}</span>
                <strong>{check.text}</strong>
                <i key={`${check.valid}-leader`} aria-hidden="true" />
                <b key={String(check.valid)}>{check.valid ? "CHECK" : "OPEN"}</b>
              </li>
            ))}
          </ol>
        </section>

        {submitted && !ready && (
          <section id="procedure-validation-error" className="abnormal-block form-abnormal" role="alert">
            <div className="procedure-code">NON-NORMAL PROCEDURE · CHECKLIST OPEN</div>
            <h2>Run not submitted</h2>
            <p>Complete the missing fields and try again.</p>
          </section>
        )}

        {mutation.isError && <RunSubmissionError error={mutation.error} />}

        <div className="form-submit-row">
          <span>{ready ? "✓ CHECKLIST COMPLETE" : "□ CHECKLIST OPEN"}</span>
          <button type="submit" disabled={mutation.isPending}>
            {mutation.isPending ? "Submitting…" : mutation.isError ? "Retry" : "Create run"}
          </button>
        </div>
      </form>
    </main>
  );
}
