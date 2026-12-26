# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the done-marker probe of a run-folder graph retries."""
from __future__ import annotations

import pytest

from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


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
