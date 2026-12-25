# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The parse-command Lambda returns every production input unchanged."""

from __future__ import annotations

from copy import deepcopy

import pytest

from src.core.models import RepoSettings
from src.services.orchestration.start_run import build_step_function_input
from src.services.resolve import handler as parse_command
from src.services.webhook.run_request import github_run_request


@pytest.mark.parametrize(
    ("action", "intent"),
    [
        ("plan", {}),
        ("drift", {}),
        ("report", {}),
        ("plan_destroy", {}),
        ("apply", {"intent_create": True}),
        ("apply", {"intent_confirm": True, "confirm_token": "abc123"}),
        ("destroy", {"intent_create": True}),
        ("destroy", {"intent_confirm": True, "confirm_token": "abc123"}),
    ],
)
def test_parse_command_returns_its_input_for_every_action(action, intent):
    request = github_run_request(
        {
            "trigger_id": "trigger-1",
            "commit_hash": "a" * 40,
            "pr_number": 17,
            "comment_id": 99,
            "event_type": "issue_comment",
            "username": "octocat",
            # Parsing this body would change the action, so equality below also
            # proves that the handler never reads it.
            "comment_body": "tf plan --all",
        },
        action=action,
        folders=["infra/a"],
        all_flag=False,
        affected_flag=False,
        delivery_id="delivery-0001",
        **intent,
    )
    settings = RepoSettings(
        trigger_id="trigger-1",
        repo_name="org/repo",
        git_url="https://github.com/org/repo.git",
    )
    state = build_step_function_input(request, settings, "1786799413753.ce05146a")
    before = deepcopy(state)

    assert parse_command.handler(state, None) == before
    assert before["action"] == action
