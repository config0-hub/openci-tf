# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The folder setting for the time between two looks for the done marker."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

import pytest

from src.core.errors import ConfigValidationError
from src.core.models import FolderConfig, MAX_POLL_SECONDS, MIN_POLL_SECONDS
from src.domain.accounts.budget import DEFAULT_OVERHEAD_SECONDS
from src.domain.config.folder_config import (
    compact_folder_config_for_outer_state,
    expand_folder_config_from_outer_state,
    parse_folder_config,
)
from src.services.run_folder import poll_done
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


def _outer_config(line: str) -> dict[str, Any]:
    return compact_folder_config_for_outer_state(
        asdict(parse_folder_config(f"account_alias: target\n{line}"))
    )


def _pending(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> dict[str, Any]:
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", lambda *_args: (None, None))
    return poll_done.handler(
        {
            "exec_id": "run",
            "attempt": 0,
            "submitted_at": 1_700_000_000.0,
            "deadline_at": "2099-01-01T00:00:00Z",
            **fields,
        },
        object(),
    )


@pytest.mark.parametrize("line", ["", "poll_seconds: 30\n"])
def test_default_is_30_and_adds_no_field_to_the_outer_state(
    monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    config = _outer_config(line)
    assert "poll_seconds" not in config
    assert FolderConfig(**config).poll_seconds == 30
    inner = expand_folder_config_from_outer_state(config)
    assert _pending(monkeypatch, folder_config=inner)["poll_seconds"] == 30


@pytest.mark.parametrize("seconds", [15, 45])
def test_folder_value_reaches_the_wait_state(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    config = _outer_config(f"poll_seconds: {seconds}\n")
    assert config["poll_seconds"] == seconds
    inner = expand_folder_config_from_outer_state(config)
    assert _pending(monkeypatch, folder_config=inner)["poll_seconds"] == seconds
    for lane in ("read", "apply", "destroy"):
        states = load_rendered_run_folder_definition(lane)["States"]
        assert states["WaitForWake"]["TimeoutSecondsPath"] == "$.probe.poll_seconds"
        assert states["WaitBeforeProbe"]["Seconds"] == 30


@pytest.mark.parametrize("fields", [{}, {"folder_config": {"timeout": 300}}])
def test_event_without_the_field_waits_30(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    assert _pending(monkeypatch, **fields)["poll_seconds"] == 30


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("14", "poll_seconds must be between 15 and 45"),
        ("46", "poll_seconds must be between 15 and 45"),
        ("fast", "poll_seconds must be an integer"),
        ("'30'", "poll_seconds must be an integer"),
        ("true", "poll_seconds must be an integer"),
        ("30.0", "poll_seconds must be an integer"),
        ("", "poll_seconds must be an integer"),
    ],
)
def test_bad_value_is_refused(value: str, message: str) -> None:
    with pytest.raises(ConfigValidationError, match=message):
        parse_folder_config(f"account_alias: target\npoll_seconds: {value}\n")


def test_limits_follow_the_fixed_overhead() -> None:
    _dispatch, queue, _install, _upload, finalize = DEFAULT_OVERHEAD_SECONDS
    assert (MIN_POLL_SECONDS, MAX_POLL_SECONDS) == (15, queue + finalize)
