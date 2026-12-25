# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How often a run-folder graph looks for the done marker, and what it retries."""
from __future__ import annotations

import math

import pytest

from src.core.models import DEFAULT_APPLY_GRACE_SECONDS, DEFAULT_DESTROY_GRACE_SECONDS
from src.domain.deadlines import compute_deadline_at, deadline_epoch
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition

# Step Functions ends an execution at this many history events.
_HISTORY_EVENT_LIMIT = 25_000
# WaitBeforeProbe writes 2 events, ProbeDone 5 and RouteProbeOutcome 2.
_EVENTS_PER_LOOP = 9
# compute_ttl refuses a folder budget above the one-hour role credential.
_LONGEST_FOLDER_BUDGET_SECONDS = 3600
_RESOLVED_AT = 1_800_000_000


def _events_until_the_deadline(
    lane: str, action: str, folder_windows: list[tuple[int, int]]
) -> int:
    """History events of one folder whose done marker never arrives."""
    deadline_at = compute_deadline_at(action, folder_windows, resolved_at=_RESOLVED_AT)
    polled_seconds = deadline_epoch(deadline_at) - _RESOLVED_AT
    wait = load_rendered_run_folder_definition(lane)["States"]["WaitBeforeProbe"]
    return math.ceil(polled_seconds / wait["Seconds"]) * _EVENTS_PER_LOOP


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "drift", "report"])
def test_longest_plan_stays_under_the_history_event_limit(action: str) -> None:
    """Read folders share the longest folder budget, however many folders run."""
    windows = [(_LONGEST_FOLDER_BUDGET_SECONDS, 0)] * 40
    assert _events_until_the_deadline("read", action, windows) < _HISTORY_EVENT_LIMIT


@pytest.mark.parametrize("folders", [1, 7])
@pytest.mark.parametrize(
    ("action", "grace"),
    [
        ("apply", DEFAULT_APPLY_GRACE_SECONDS),
        ("destroy", DEFAULT_DESTROY_GRACE_SECONDS),
    ],
)
def test_longest_mutation_stays_under_the_history_event_limit(
    action: str, grace: int, folders: int
) -> None:
    """A mutation folder polls against the deadline of the whole run.

    Known edge: at a 10 s wait, eight folders at the longest budget do not fit.
    The execution then ends at the event limit with no failure manifest. That also
    needs a done marker that never arrives and a lost engine finalizer.
    """
    windows = [(_LONGEST_FOLDER_BUDGET_SECONDS, grace)] * folders
    assert _events_until_the_deadline(action, action, windows) < _HISTORY_EVENT_LIMIT


@pytest.mark.parametrize("lane", ["read", "apply", "destroy"])
def test_probe_retries_only_lambda_service_errors(lane: str) -> None:
    """CredentialExpiredError has its own route, so States.ALL must not be retried."""
    probe = load_rendered_run_folder_definition(lane)["States"]["ProbeDone"]
    assert probe.get("Retry") == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
            ],
            "IntervalSeconds": 1,
            "MaxAttempts": 3,
            "BackoffRate": 2,
        }
    ]
