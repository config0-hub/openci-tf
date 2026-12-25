# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The cause a failed folder execution shows in Step Functions."""
from __future__ import annotations

from typing import Any

import pytest

from src.domain.engine.execution_id import compose_execution_id
from src.services.run_folder import poll_done, write_failure_manifest
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition
from tests.unit.manifest_fixtures import committed_success_plan_manifest

_EXEC_ID = compose_execution_id("run", "infra/a", 0)
_STARTED_AT = "2026-08-10T12:00:00Z"


def _state(**overrides: Any) -> dict[str, Any]:
    return {
        "rules_commit": None,
        "rules_tree": None,
        "run_id": "run",
        "folder": "infra/a",
        "action": "plan",
        "account_id": "123456789012",
        "attempt": 0,
        "repo_name": "org/repo",
        "commit_hash": "c" * 40,
        **overrides,
    }


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "pkg")
    monkeypatch.setenv("LANE_MODE", "read")


def _cause_shown(state: dict[str, Any]) -> object:
    """Run the writer and read its result the way the rendered Fail state does."""
    summary = write_failure_manifest.handler(
        {"event": state, "execution_started_at": _STARTED_AT}, object()
    )
    assert "failure_cause" in summary
    states = load_rendered_run_folder_definition("read")["States"]
    assert states["WriteFailureManifest"]["ResultPath"] == "$.failure"
    assert states["FolderExecutionFailed"] == {
        "Type": "Fail",
        "Error": "FolderExecutionFailed",
        "CausePath": "$.failure.failure_cause",
    }
    return summary["failure_cause"]


def test_timeout_has_a_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        write_failure_manifest, "put_json_create_only", lambda *_args: "v1"
    )
    probe = poll_done.handler(
        {
            "exec_id": _EXEC_ID,
            "budget": 1,
            "deadline_at": "2000-01-01T00:00:00Z",
            "attempt": 0,
            "submitted_at": 1_700_000_000.0,
            "done_baseline_version_id": None,
        },
        object(),
    )
    assert probe["probe_status"] == "expired"

    cause = _cause_shown(_state(probe=probe))

    assert cause == f"done marker deadline exceeded for {_EXEC_ID}"


def test_already_succeeded_manifest_has_a_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """The committed manifest wins, and a succeeded one holds no error text."""
    committed = committed_success_plan_manifest(
        execution_id=_EXEC_ID, commit_hash="c" * 40
    )

    def refuse(*_args: Any) -> None:
        raise ValueError("exists")

    monkeypatch.setattr(write_failure_manifest, "put_json_create_only", refuse)
    monkeypatch.setattr(
        write_failure_manifest, "get_bounded_json", lambda *_args: committed
    )

    cause = _cause_shown(_state(failure_reason="late failure"))

    assert cause == "folder execution failed after failure manifest persistence"
