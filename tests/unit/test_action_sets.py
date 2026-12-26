# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which actions each check accepts, set by set and check by check."""
from __future__ import annotations

from importlib import import_module
from typing import Any, Callable

import pytest

from src.domain.accounts.budget import default_budget_for_action
from src.domain.deadlines import compute_deadline_at
from src.services.run_folder.persist_retry_attempt import CredentialRetry

_ALL = frozenset({"plan", "drift", "report", "plan_destroy", "apply", "destroy"})
_READ = frozenset({"plan", "drift", "report", "plan_destroy"})
_MUTATION = frozenset({"apply", "destroy"})

_NAMED_SETS = [
    ("src.domain.cmd_builder.script_generator", "_SAFE_VERBS", _ALL),
    ("src.domain.config.outer_state", "_SAFE_ACTIONS", _ALL),
    ("src.domain.engine.outer_execution_id", "_MANAGED_ACTIONS", _ALL),
    ("src.services.resolve.validate_and_resolve", "_SAFE_ACTIONS", _ALL),
    ("src.services.run_folder.prepare_and_submit", "_SAFE_ACTIONS", _ALL),
    ("src.domain.accounts.target_session", "_READ_ACTIONS", _READ),
    ("src.domain.run.request", "_SAFE_ACTIONS", _READ),
    ("src.services.run_folder.prepare_and_submit", "_READ_ACTIONS", _READ),
    ("src.services.webhook.handler", "_SAFE_ACTIONS", _READ),
    ("src.domain.accounts.target_session", "_MUTATION_ACTIONS", _MUTATION),
    ("src.domain.run.request", "_MUTATION_ACTIONS", _MUTATION),
    ("src.services.resolve.validate_and_resolve", "_MUTATION_ACTIONS", _MUTATION),
    ("src.services.run_folder.notify", "_MUTATION_ACTIONS", _MUTATION),
    # This one is not equal to any set above.
    ("src.domain.run.request", "_API_ACTIONS", frozenset({"plan", "drift", "report"})),
]


@pytest.mark.parametrize(("module", "name", "expected"), _NAMED_SETS)
def test_each_action_set_by_module_and_value(
    module: str, name: str, expected: frozenset[str]
) -> None:
    assert getattr(import_module(module), name) == expected


def test_failure_manifest_action_sets_by_lane() -> None:
    module = import_module("src.services.run_folder.write_failure_manifest")
    assert module._ALLOWED_ACTIONS_BY_LANE == {
        "read": _READ,
        "apply": frozenset({"apply"}),
        "destroy": frozenset({"destroy"}),
    }


def _budget(action: str) -> object:
    return default_budget_for_action(action, 600)


def _deadline(action: str) -> object:
    return compute_deadline_at(action, [(600, 15), (900, 60)], resolved_at=1_700_000_000)


def _retry(action: str) -> object:
    state: dict[str, Any] = {
        "run_id": "r" * 32,
        "folder": "infra/a",
        "action": action,
        "account_id": "123456789012",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "attempt": 0,
        "submitted_at": 1_700_000_000,
        "source_plan_run_id": "plan-run",
    }
    return CredentialRetry.from_event(state).attempt


_LONGEST_WINDOW = "2023-11-14T22:28:20Z"
_SUMMED_WINDOWS = "2023-11-14T22:39:35Z"

_INLINE_CHECKS: list[tuple[Callable[[str], object], dict[str, object], str]] = [
    (_budget, dict.fromkeys(_ALL, 740), "unknown action: rename"),
    (
        _deadline,
        {
            **dict.fromkeys(_READ, _LONGEST_WINDOW),
            **dict.fromkeys(_MUTATION, _SUMMED_WINDOWS),
        },
        "unknown action: rename",
    ),
    (
        _retry,
        dict.fromkeys(_ALL, 0),
        "credential retry received unsupported action: rename",
    ),
]


@pytest.mark.parametrize(("check", "accepted", "refusal"), _INLINE_CHECKS)
def test_inline_checks_accept_or_reject_every_action(
    check: Callable[[str], object], accepted: dict[str, object], refusal: str
) -> None:
    assert {action: check(action) for action in sorted(_ALL)} == accepted
    with pytest.raises(ValueError) as refused:
        check("rename")
    assert str(refused.value) == refusal
