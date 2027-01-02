# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Terminal evidence selection and failure-manifest boundaries (review MARKER/STOP probes)."""

from __future__ import annotations

import json

import pytest

from src.domain.engine.result import derive_error_from_steps, parse_result
from src.domain.engine.step_terminal import (
    bounded_step_output_message,
    lambda_task_error_fields,
    submission_outcome_unknown,
)
from src.domain.formatters.artifacts import mutation_state
from src.services.run_folder import write_failure_manifest


def test_iam_getrole_error_keeps_provider_access_denied_continuation() -> None:
    output = (
        "Refreshing state...\n"
        "Error: reading IAM Role (probe): operation error IAM: GetRole,\n"
        "https response error StatusCode: 403, RequestID: abc-123,\n"
        "api error AccessDenied: User is not authorized to perform: iam:GetRole\n"
        "with an explicit deny in an identity-based policy"
    )
    derived = derive_error_from_steps([{"status": "failed", "output": output}])
    assert derived is not None
    assert "AccessDenied" in derived
    assert "iam:GetRole" in derived


def test_expired_token_without_error_prefix() -> None:
    derived = derive_error_from_steps(
        [
            {
                "status": "failed",
                "exit_code": 1,
                "output": "ExpiredToken: credential expired",
            }
        ]
    )
    assert derived == "ExpiredToken: credential expired"


def test_actionable_not_set_wins_over_curl_noise() -> None:
    output = "Dload  Upload   Total   Spent    Left  Speed\nAPI key not set"
    derived = derive_error_from_steps([{"status": "failed", "output": output}])
    assert derived == "API key not set"


def test_s3_slowdown_xml_surfaces_code_without_bucket_or_raw_document() -> None:
    slowdown_xml = (
        "<Error><Code>SlowDown</Code><Message>Please reduce your request rate.</Message>"
        "<Bucket>openci-tf-tmp-123456789012</Bucket></Error>"
    )
    output = "x" * 40 + "\n" + slowdown_xml
    message = bounded_step_output_message(output, exit_code=1)
    assert message == "SlowDown: Please reduce your request rate."
    assert "openci-tf-tmp" not in (message or "")
    derived = derive_error_from_steps([{"status": "failed", "output": output, "exit_code": 1}])
    assert derived == message


@pytest.mark.parametrize(
    "output,expected",
    [
        ("password=Synt7A!\nError: rejected Synt7A!\n", "Error: rejected ***"),
        (
            "Error: saved plan is stale\nlocal-exec: AccessDenied SYNTHETIC_OPAQUE_VALUE\n",
            "Error: saved plan is stale",
        ),
        (
            "Error: actual failure\n\nError: bogus SYNTHETIC_OPAQUE_VALUE\n",
            "Error: actual failure",
        ),
        ("SYNTHETIC_OPAQUE_VALUE\n", "step failed with exit code 1"),
    ],
)
def test_bounded_step_message_prefers_first_error_not_tail_noise(
    output: str, expected: str
) -> None:
    message = bounded_step_output_message(output, exit_code=1)
    assert message is not None
    assert message == expected
    derived = derive_error_from_steps(
        [{"status": "failed", "output": output, "exit_code": 1}]
    )
    assert derived == expected


def test_marker_probe_failure_reason_matches_parse_result() -> None:
    for msg in (
        "password=Synt7A!\nError: rejected Synt7A!",
        "Error: saved plan is stale\nlocal-exec: AccessDenied SYNTHETIC_OPAQUE_VALUE",
    ):
        step = {
            "step_name": "step-0",
            "status": "failed",
            "exit_code": 1,
            "duration_seconds": 1.0,
            "output": msg,
        }
        res = parse_result({"trigger_id": "t", "status": "failed", "steps": [step]}, "t")
        reason = write_failure_manifest._failure_reason({"probe": {"error": res.error}})
        assert "SYNTHETIC_OPAQUE_VALUE" not in reason
        assert reason.startswith("Error:")


@pytest.mark.parametrize(
    ("error_type", "message", "unknown"),
    [
        ("EngineAckError", "engine submission outcome unknown", True),
        ("ConnectionClosedError", "Connection was closed before we received a valid response", True),
        ("ValueError", "no trusted Config0 executor selection for this approved plan", False),
        ("BudgetUnmintableError", "execution budget exceeds deployed worker timeout", False),
    ],
)
def test_lost_submission_classification(
    error_type: str, message: str, unknown: bool
) -> None:
    assert (
        submission_outcome_unknown(error_type=error_type, message=message) is unknown
    )


@pytest.mark.parametrize("error_key", ["ConnectionClosedError", "EngineAckError", "ValueError"])
def test_stop_probe_manifest_never_keeps_lambda_json_cause(
    monkeypatch: pytest.MonkeyPatch, error_key: str
) -> None:
    for name in ("TMP_BUCKET_NAME", "DONE_BUCKET_NAME", "PACKAGE_BUCKET_NAME", "LANE_MODE"):
        monkeypatch.setenv(name, name.lower())
    messages = {
        "ConnectionClosedError": "Connection was closed before we received a valid response",
        "EngineAckError": "engine submission outcome unknown",
        "ValueError": "no trusted Config0 executor selection for this approved plan",
    }
    event = {
        "action": "apply",
        "run_id": "run",
        "folder": "infra/app",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "account_id": "123456789012",
        "attempt": 0,
        "source_plan_run_id": "plan-run",
        "rules_commit": None,
        "rules_tree": None,
        "error": {
            "Error": error_key,
            "Cause": json.dumps(
                {
                    "errorMessage": messages[error_key],
                    "errorType": error_key,
                    "stackTrace": ['  File "/var/task/src/synthetic.py", line 10 in handler'],
                }
            ),
        },
    }
    parsed_message, parsed_type = lambda_task_error_fields(event["error"])
    assert parsed_message == messages[error_key]
    assert parsed_type == error_key
    reason = write_failure_manifest._failure_reason(event)
    assert "stackTrace" not in reason
    assert "errorMessage" not in reason
    assert "synthetic.py" not in reason
    assert messages[error_key] in reason
    record = write_failure_manifest.build_failure(event, "2099-01-01T00:00:00Z")
    if error_key in {"ConnectionClosedError", "EngineAckError"}:
        assert record.outcome.get("status") == "unknown"
        assert mutation_state(record.outcome) == "unknown"
        assert record.outcome.get("succeeded") is not True
    else:
        assert record.outcome.get("succeeded") is False
        assert mutation_state(record.outcome) == "failed"


def test_read_lane_ambiguous_submit_records_failed_for_checked_actions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("TMP_BUCKET_NAME", "DONE_BUCKET_NAME", "PACKAGE_BUCKET_NAME", "LANE_MODE"):
        monkeypatch.setenv(name, name.lower())
    monkeypatch.setenv("LANE_MODE", "read")
    event = {
        "action": "plan",
        "run_id": "run",
        "folder": "infra/app",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "account_id": "123456789012",
        "attempt": 0,
        "rules_commit": None,
        "rules_tree": None,
        "error": {
            "Error": "EngineAckError",
            "Cause": json.dumps(
                {
                    "errorMessage": "engine submission outcome unknown",
                    "errorType": "EngineAckError",
                }
            ),
        },
    }
    record = write_failure_manifest.build_failure(event, "2099-01-01T00:00:00Z")
    assert record.outcome.get("status") != "unknown"
    assert mutation_state(record.outcome) == "failed"
    assert "engine submission outcome unknown" in str(record.outcome.get("error"))