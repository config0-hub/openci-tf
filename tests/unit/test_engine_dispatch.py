# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Engine dispatch and private failure evidence, without network access."""
import json
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectionClosedError

from src.core.errors import EngineAckError, MalformedResultError
from src.domain.engine.prepare import prepare_and_submit
from src.domain.engine.result import parse_result
from src.platform.aws import engine


def test_lost_init_response_sends_one_request(monkeypatch):
    session = boto3.Session("test", "test", region_name="us-east-1")
    monkeypatch.setattr(boto3, "client", session.client)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "2")
    client = engine._lambda_client()
    send = Mock(side_effect=ConnectionClosedError(endpoint_url="https://example.invalid"))
    monkeypatch.setattr(client._endpoint.http_session, "send", send)
    with pytest.raises(ConnectionClosedError):
        engine.invoke_init_job("init", {"trigger_id": "run"})
    send.assert_called_once()


@pytest.mark.parametrize("error", [
    RuntimeError("ExpiredToken while reading acknowledgement"),
    ClientError({"Error": {"Code": "InternalError", "Message": "ExpiredToken"}}, "StartExecution"),
    ClientError({"Error": {"Code": "ExpiredToken"}, "ResponseMetadata": {"RetryAttempts": 1}}, "StartExecution"),
])
def test_ambiguous_dispatch_cannot_look_like_preparation_expiry(error):
    submit = Mock(side_effect=error)
    with pytest.raises(EngineAckError) as caught:
        prepare_and_submit(
            payload={"trigger_id": "run"}, secrets={}, encrypt=lambda p: p,
            package=lambda p: p, upload=lambda _: None, submit=submit,
        )
    submit.assert_called_once()
    assert "ExpiredToken" not in str(caught.value)


@pytest.mark.parametrize("classification", [
    "codebuild_timed_out_without_result", "codebuild_failed_without_result",
    "codebuild_succeeded_without_result", "codebuild_stopped_without_result",
    "codebuild_terminal_result_missing",
])
@pytest.mark.parametrize("size", [0, 2500])
def test_finalizer_only_returns_failure_class(classification, size):
    context = json.dumps({"Cause": "private ExpiredToken" + "z" * size, "Error": "States.TaskFailed"})
    marker = {"trigger_id": "run", "steps": [], "status": "failed",
              "error": f"{classification}: terminal_context={context}"}
    result = parse_result(marker, "run")
    assert not result.succeeded
    assert result.error == classification
    assert not result.credential_expired
    with pytest.raises(MalformedResultError):
        parse_result({**marker, "status": "succeeded"}, "run")


def test_long_worker_failure_keeps_raw_error_private():
    marker = {"trigger_id": "run", "steps": [], "status": "failed",
              "error": "private ExpiredToken" + "z" * 2500}
    result = parse_result(marker, "run")
    assert not result.succeeded and not result.credential_expired
    assert result.error and "private" not in result.error


@pytest.mark.parametrize("classification", ["sops_key_expired", "execution timed out at 900 seconds"])
def test_long_worker_failure_preserves_known_class(classification):
    marker = {"trigger_id": "run", "status": "failed", "steps": [],
              "error": f"{classification}: private " + "z" * 2500}
    result = parse_result(marker, "run")
    assert not result.succeeded
    assert result.error == classification


@pytest.mark.parametrize("operation", ["StartExecution", "Invoke"])
def test_first_dispatch_rejected_for_expiry_can_retry(operation):
    rejected = ClientError({"Error": {"Code": "ExpiredToken"},
                            "ResponseMetadata": {"RetryAttempts": 0}}, operation)
    with pytest.raises(ClientError, match="ExpiredToken"):
        prepare_and_submit(
            payload={"trigger_id": "run"}, secrets={}, encrypt=lambda p: p,
            package=lambda p: p, upload=lambda _: None, submit=Mock(side_effect=rejected),
        )
