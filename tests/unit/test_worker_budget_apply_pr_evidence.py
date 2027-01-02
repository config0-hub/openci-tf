# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Worker budget and lost-submission failures must match registry-backed PR headlines."""

from __future__ import annotations

import json
from typing import Any

import pytest

from src.domain.engine.result import parse_result
from src.domain.formatters.artifacts import _row_state, mutation_state
from src.platform.aws import run_registry
from src.services.render import handler as render
from src.services.run_folder import write_failure_manifest
from tests.helpers.comment_client import CommentClient
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO
from tests.unit.test_render_publication_defer import (
    _InMemoryPublicationStore,
    _patch_render_env,
)

_RUN = "1787000000000.abc12345"
_FOLDER = "infra/app"
_ACCOUNT = "123456789012"
_BUDGET_EVENT = {
    "action": "apply",
    "run_id": _RUN,
    "folder": _FOLDER,
    "repo_name": REPO,
    "commit_hash": HEAD_SHA,
    "account_id": _ACCOUNT,
    "attempt": 0,
    "source_plan_run_id": "plan-run",
    "rules_commit": None,
    "rules_tree": None,
    "error": {
        "Error": "BudgetUnmintableError",
        "Cause": json.dumps(
            {
                "errorMessage": "execution budget exceeds deployed worker timeout",
                "errorType": "BudgetUnmintableError",
            }
        ),
    },
}

_STOP_MESSAGES = {
    "ConnectionClosedError": "Connection was closed before we received a valid response",
    "EngineAckError": "engine submission outcome unknown",
    "ValueError": "no trusted Config0 executor selection for this approved plan",
}


def _env_failure_manifest(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    for name in ("TMP_BUCKET_NAME", "DONE_BUCKET_NAME", "PACKAGE_BUCKET_NAME"):
        monkeypatch.setenv(name, name.lower())
    monkeypatch.setenv("LANE_MODE", action)


def _registry_row_from_failure(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]
) -> dict[str, Any]:
    """Mirror write_failure_manifest handler registry row fields from the real manifest path."""
    _env_failure_manifest(monkeypatch, str(event.get("action") or "apply"))
    record = write_failure_manifest.build_failure(event, "2099-01-01T00:00:00Z")
    _, _, registry_status = write_failure_manifest._authoritative_summary(
        event=event,
        manifest=record.manifest,
        exec_id=record.exec_id,
        action=record.action,
        tmp_bucket=record.tmp_bucket,
        done_bucket=record.done_bucket,
        account_id=record.account_id,
        folder=record.folder,
        attempt=record.attempt,
        folder_keys=record.layout.folder_keys,
        pr_number=record.layout.pr_number,
        pointer_type=record.layout.pointer_type,
    )
    return {
        "folder": record.folder,
        "account_id": record.account_id,
        "execution_id": record.exec_id,
        "attempt": record.attempt,
        "status": registry_status,
        "outcome": record.outcome,
        "manifest_s3_uri": record.manifest["manifest_s3_uri"],
        "manifest_sha256": record.manifest["manifest_sha256"],
    }


def _deliver_event(action: str) -> dict[str, Any]:
    return {
        "publish_pending_github_pr": True,
        "run_id": _RUN,
        "action": action,
        "webhook_info": {
            "repo_name": REPO,
            "pr_number": PR_NUMBER,
            "commit_hash": HEAD_SHA,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }


def _stop_failure_event(action: str, error: str) -> dict[str, Any]:
    event: dict[str, Any] = {
        "action": action,
        "run_id": _RUN,
        "folder": _FOLDER,
        "repo_name": REPO,
        "commit_hash": HEAD_SHA,
        "account_id": _ACCOUNT,
        "attempt": 0,
        "source_plan_run_id": "plan-run",
        "rules_commit": None,
        "rules_tree": None,
    }
    if error == "expiry":
        event["probe"] = {"failure_reason": "done marker deadline exceeded for test"}
        return event
    if error == "marker":
        step = {
            "step_name": "step-0",
            "status": "failed",
            "exit_code": 1,
            "duration_seconds": 1.0,
            "output": "SYNTHETIC_OPAQUE_VALUE",
        }
        event["probe"] = {
            "error": parse_result(
                {"trigger_id": "t", "status": "failed", "steps": [step]},
                "t",
            ).error
        }
        return event
    event["error"] = {
        "Error": error,
        "Cause": json.dumps(
            {
                "errorMessage": _STOP_MESSAGES[error],
                "errorType": error,
                "stackTrace": ['  File "/var/task/src/synthetic.py", line 10 in handler'],
            }
        ),
    }
    return event


def _render_pipeline_failure_body(
    monkeypatch: pytest.MonkeyPatch,
    *,
    row: dict[str, Any],
    failed_step: str = "RunFoldersSequential",
    action: str = "apply",
    defer: bool = False,
) -> str:
    store = _InMemoryPublicationStore()
    if defer:
        store.install(monkeypatch)
        store.attach_save(monkeypatch)
    client = CommentClient()
    _patch_render_env(monkeypatch, client)
    monkeypatch.setattr(run_registry, "list_folder_records", lambda _run: [row])
    monkeypatch.setattr(run_registry, "get_run", lambda _run: {})
    monkeypatch.setattr(run_registry, "get_folder_submission", lambda *_: None)
    monkeypatch.setattr(render, "_verified_manifest", lambda *_a, **_k: None)
    monkeypatch.setattr(render, "_stopped_mutation_links", lambda *_a, **_k: ({}, frozenset(), {}))
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_a, **_k: None)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *_a, **_k: True)
    render.handler(
        {
            "action": action,
            "run_id": _RUN,
            "folders": [_FOLDER],
            "defer_github_publication": defer,
            "execution_arn": f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf:{_RUN}",
            "pipeline_failure": {"failed_step": failed_step, "action": action},
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "webhook_info": {
                "repo_name": REPO,
                "pr_number": PR_NUMBER,
                "commit_hash": HEAD_SHA,
            },
        },
        None,
    )
    if defer:
        assert not client.posted
        render.handler(_deliver_event(action), None)
    assert client.posted
    return client.posted[-1]


def test_stale_registry_status_failed_still_unknown_when_outcome_records_ambiguity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _registry_row_from_failure(
        monkeypatch,
        _stop_failure_event("apply", "EngineAckError"),
    )
    assert row["status"] == "unknown"
    assert mutation_state(row["outcome"]) == "unknown"
    stale_coarse_status = {**row, "status": "failed"}
    body = _render_pipeline_failure_body(monkeypatch, row=stale_coarse_status, defer=True)
    assert body.startswith("## Apply result unknown ❔")
    assert "engine submission outcome unknown" in body
    assert "sent to Lambda" not in body
    assert "sent to CodeBuild" not in body
    assert "CodeBuild job" not in body
    assert "succeeded ✅" not in body


def test_registry_row_status_follows_failure_manifest_not_a_hardcoded_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env_failure_manifest(monkeypatch, "apply")
    ack_row = _registry_row_from_failure(
        monkeypatch,
        _stop_failure_event("apply", "EngineAckError"),
    )
    assert ack_row["status"] == "unknown"
    assert mutation_state(ack_row["outcome"]) == "unknown"
    budget_row = _registry_row_from_failure(monkeypatch, _BUDGET_EVENT)
    assert budget_row["status"] == "failed"
    assert mutation_state(budget_row["outcome"]) == "failed"
    assert "worker timeout" in str(budget_row["outcome"].get("error", ""))


def test_worker_budget_failure_reaches_apply_pr_without_submission_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _registry_row_from_failure(monkeypatch, _BUDGET_EVENT)
    body = _render_pipeline_failure_body(monkeypatch, row=row)
    assert body.startswith("## Apply failed ❌")
    assert "worker timeout" in body
    assert "sent to Lambda" not in body
    assert "sent to CodeBuild" not in body
    assert "sent, no result recorded" not in body
    assert "CodeBuild job" not in body


def test_worker_budget_failure_reaches_apply_pr_on_deferred_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _registry_row_from_failure(monkeypatch, _BUDGET_EVENT)
    body = _render_pipeline_failure_body(monkeypatch, row=row, defer=True)
    assert body.startswith("## Apply failed ❌")
    assert "worker timeout" in body
    assert "sent to Lambda" not in body
    assert "sent to CodeBuild" not in body


def test_worker_budget_before_folders_start_reads_not_initiated_without_executor_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _registry_row_from_failure(monkeypatch, _BUDGET_EVENT)
    body = _render_pipeline_failure_body(
        monkeypatch,
        row=row,
        failed_step="ValidateAndResolve",
    )
    assert body.startswith("## Apply not started ❌")
    assert "worker timeout" not in body
    assert "sent to Lambda" not in body
    assert "sent to CodeBuild" not in body
    assert "CodeBuild job" not in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(
    ("error", "headline_prefix"),
    [
        ("ConnectionClosedError", "## {title} result unknown ❔"),
        ("EngineAckError", "## {title} result unknown ❔"),
        ("ValueError", "## {title} failed ❌"),
        ("expiry", "## {title} result unknown ❔"),
        ("marker", "## {title} failed ❌"),
    ],
)
def test_stop_probe_headlines_use_registry_outcome_on_deferred_delivery(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    error: str,
    headline_prefix: str,
) -> None:
    event = _stop_failure_event(action, error)
    row = _registry_row_from_failure(monkeypatch, event)
    render_state = _row_state(row)
    if error in {"ConnectionClosedError", "EngineAckError"}:
        assert row["status"] == "unknown"
        assert render_state == "unknown"
    elif error == "expiry":
        assert row["status"] == "failed"
        assert render_state == "unknown"
    else:
        assert row["status"] == "failed"
        assert render_state == "failed"
    title = "Apply" if action == "apply" else "Destroy"
    expected_headline = headline_prefix.format(title=title)
    body = _render_pipeline_failure_body(
        monkeypatch,
        row=row,
        action=action,
        defer=True,
    )
    assert body.startswith(expected_headline)
    assert "errorMessage" not in body
    assert "stackTrace" not in body
    assert "sent to Lambda" not in body
    assert "sent to CodeBuild" not in body
    assert "CodeBuild job" not in body
    if error == "ValueError":
        assert "no trusted Config0 executor selection" in body