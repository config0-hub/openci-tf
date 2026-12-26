# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The intent Lambdas log why they ignored a command."""
from __future__ import annotations

import logging
from typing import Any

import pytest
import requests

from src.services.intent import handler as intent

_RUN_ID = "1800000000500.782994e3"


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(intent.create_handler, id="create"),
        pytest.param(intent.confirm_handler, id="confirm"),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(requests.HTTPError("502 Server Error: Bad Gateway"), id="github-error"),
        pytest.param(intent.PullRequestNotOpenError("pull request is closed"), id="closed"),
    ],
)
def test_ignored_intent_logs_why_the_pull_request_was_not_used(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    handler: Any,
    error: Exception,
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(intent, "_current_pr_head_sha", fail)
    monkeypatch.setattr(
        intent, "_closed_pr_intent_failure", lambda *_args: {"intent_failed": True}
    )

    result = handler(
        {
            "run_id": _RUN_ID,
            "action": "apply",
            "confirm_token": "deadbeef",
            "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "trigger_id": "trigger-1"},
            "settings": {},
        },
        None,
    )

    assert result == {"intent_failed": True}
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert str(error) in warning.getMessage()
    assert getattr(warning, "run_id") == _RUN_ID
    assert "deadbeef" not in caplog.text
