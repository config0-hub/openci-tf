# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The first log line of the render, intent and resolve Lambdas names the run."""
from __future__ import annotations

import logging
from typing import Any

import pytest
import requests

from src.services.intent import handler as intent
from src.services.render import handler as render
from src.services.resolve import validate_and_resolve

_RUN_ID = "1800000000500.782994e3"
_FOLDER_STATE = {
    "folder": "infra/a",
    "account_id": "123456789012",
    "execution_id": "exec-a",
    "attempt": 0,
}


def _start_line(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    record = caplog.records[0]
    assert record.levelno == logging.INFO
    assert record.getMessage().endswith("handler invoked")
    return record


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {
                "placeholder": True,
                "run_id": _RUN_ID,
                "webhook_info": {"notification_target": {"type": "registry"}},
            },
            id="render",
        ),
        pytest.param(
            {
                "normalize_folder_outcome": True,
                "state": {**_FOLDER_STATE, "run_id": _RUN_ID},
            },
            id="normalize",
        ),
    ],
)
def test_render_start_line_has_the_run_id(
    caplog: pytest.LogCaptureFixture, event: dict[str, Any]
) -> None:
    render.handler(event, None)

    assert getattr(_start_line(caplog), "run_id") == _RUN_ID


def test_render_start_line_without_run_id_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    outcome = render.handler({"normalize_folder_outcome": True, "state": _FOLDER_STATE}, None)

    assert outcome["error"] == "nested execution failed"
    assert getattr(_start_line(caplog), "run_id") is None
    # A call without a state fails on its own check, not on the log line.
    with pytest.raises(TypeError, match="folder outcome normalization requires state"):
        render.handler({"normalize_folder_outcome": True, "state": None}, None)


@pytest.mark.parametrize(
    ("handler", "action"),
    [
        pytest.param(intent.create_handler, "apply", id="intent-create"),
        pytest.param(intent.confirm_handler, "apply", id="intent-confirm"),
        pytest.param(validate_and_resolve.handler, "plan", id="validate-and-resolve"),
    ],
)
def test_intent_and_resolve_start_lines_have_the_run_id(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    handler: Any,
    action: str,
) -> None:
    """The line is there when the handler fails on its first call to the outside."""

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("token read failed")

    monkeypatch.setattr(intent, "_current_pr_head_sha", fail)
    monkeypatch.setattr(validate_and_resolve, "get_github_token", fail)
    event = {
        "run_id": _RUN_ID,
        "action": action,
        "confirm_token": "deadbeef",
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "trigger_id": "trigger-1"},
        "settings": {"ssm_openci_tf_github_token": "/openci-tf/clone-token/test"},
    }

    with pytest.raises(RuntimeError, match="token read failed"):
        handler(event, None)

    record = _start_line(caplog)
    assert getattr(record, "run_id") == _RUN_ID
    assert getattr(record, "action") == action
    assert "deadbeef" not in caplog.text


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
