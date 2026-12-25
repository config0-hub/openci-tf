# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a credential retry records before the folder is submitted again."""
from __future__ import annotations

from typing import Any

import boto3
import pytest

from src.services.run_folder import persist_retry_attempt

_RUN_ID = "r" * 32
_COMPOSED_EXECUTION_ID = f"{_RUN_ID}.d6f1589f8762.0"


def _state(**overrides: Any) -> dict[str, Any]:
    state = {
        "run_id": _RUN_ID,
        "folder": "infra/a",
        "action": "plan",
        "account_id": "123456789012",
        "attempt": 0,
        "budget": 740,
        "deadline_at": "2027-01-15T08:30:00Z",
        "step_index": 0,
        "folder_config": {"account_alias": "target"},
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "rules_commit": None,
        "rules_tree": None,
        "error": {"Error": "CredentialExpiredError", "Cause": "expired"},
    }
    state.update(overrides)
    return state


def _refuse_aws(*args: Any, **_kwargs: Any) -> None:
    raise AssertionError(f"a credential retry must not call AWS: {args}")


@pytest.mark.parametrize(
    ("event", "execution_id", "submitted_at"),
    [
        pytest.param(
            {"event": _state(), "execution_started_at": "2027-01-15T08:00:00Z"},
            None,
            "2027-01-15T08:00:00Z",
            id="expired-in-prepare",
        ),
        pytest.param(
            {
                "event": _state(
                    result={
                        "attempt": 0,
                        "exec_id": "engine-execution-1",
                        "submitted_at": 1_800_000_000.0,
                    }
                ),
                "execution_started_at": "2027-01-15T08:00:00Z",
            },
            "engine-execution-1",
            1_800_000_000.0,
            id="expired-after-submit",
        ),
    ],
)
def test_retry_handler_writes_no_manifest_and_pins_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, Any],
    execution_id: str | None,
    submitted_at: object,
) -> None:
    attempts: list[dict[str, Any]] = []
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp-bucket")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done-bucket")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "package-bucket")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("LANE_MODE", "read")
    # No S3 write, and no second registry write besides the one captured below.
    monkeypatch.setattr(boto3, "client", _refuse_aws)
    monkeypatch.setattr(boto3, "resource", _refuse_aws)
    monkeypatch.setattr(
        persist_retry_attempt,
        "put_folder_attempt",
        lambda **kwargs: attempts.append(kwargs),
    )

    returned = persist_retry_attempt.handler(event, object())

    assert attempts == [
        {
            "run_id": _RUN_ID,
            "folder": "infra/a",
            "account_id": "123456789012",
            "execution_id": execution_id or _COMPOSED_EXECUTION_ID,
            "attempt": 0,
            "status": "failed",
            "manifest_s3_uri": None,
            "manifest_sha256": None,
            "outcome": {
                "succeeded": False,
                "error": "credential expired before retry",
                "credential_expired": True,
            },
            "deadline_at": "2027-01-15T08:30:00Z",
        }
    ]
    expected = _state(attempt=1, submitted_at=submitted_at)
    del expected["error"]
    assert returned == expected
