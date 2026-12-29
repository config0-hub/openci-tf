# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Engine dispatch and private failure evidence, without network access."""
import io
import json
from unittest.mock import Mock, call

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectionClosedError, ReadTimeoutError

from src.core.errors import DeadlineExceededError, EngineAckError, MalformedResultError
from src.domain.deadlines import remaining_seconds
from src.domain.engine import prepare
from src.domain.engine.prepare import prepare_and_submit
from src.domain.engine.result import parse_result
from src.platform.aws import engine
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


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


def _throttle(*, operation="Invoke", code="TooManyRequestsException", status=429, retries=0):
    return ClientError({
        "Error": {"Code": code},
        "ResponseMetadata": {"HTTPStatusCode": status, "RetryAttempts": retries},
    }, operation)


def _dispatch(*, upload=None, pre_submit=None):
    return prepare_and_submit(
        payload={"trigger_id": "run", "done_endpoint": "s3://done/run/done"},
        secrets={}, encrypt=lambda path: path, package=lambda path: path,
        upload=upload or Mock(), pre_submit=pre_submit,
        submit=lambda payload: engine.invoke_init_job("init", payload),
    )


@pytest.fixture
def init_client(monkeypatch):
    client = Mock()
    monkeypatch.setattr(engine, "_lambda_client", lambda: client)
    monkeypatch.setattr(prepare, "time", Mock())
    return client


def test_read_init_throttle_reuses_upload_and_trigger_with_fresh_submission_time(init_client):
    prepare.time.time.side_effect = [100.0, 101.0]
    init_client.invoke.side_effect = [
        _throttle(), {"Payload": io.BytesIO(b'{"status":"ok","trigger_id":"run"}')},
    ]
    upload = Mock()
    result = _dispatch(upload=upload)
    upload.assert_called_once()
    first, second = init_client.invoke.call_args_list
    assert first == second
    assert json.loads(second.kwargs["Payload"]) == result["payload"]
    assert result["submitted_at"] == 101.0


def test_repeated_read_init_throttles_stop_at_existing_lambda_retry_budget(init_client):
    policy, = load_rendered_run_folder_definition("read")["States"]["ProbeDone"]["Retry"]
    assert "Lambda.TooManyRequestsException" in policy["ErrorEquals"]
    init_client.invoke.side_effect = _throttle()
    with pytest.raises(ClientError, match="TooManyRequestsException"):
        _dispatch()
    assert init_client.invoke.call_count == 1 + policy["MaxAttempts"]
    assert prepare.time.sleep.call_args_list == [
        call(policy["IntervalSeconds"] * policy["BackoffRate"] ** n)
        for n in range(policy["MaxAttempts"])
    ]


def test_read_init_throttle_cannot_dispatch_after_deadline(init_client):
    init_client.invoke.side_effect = _throttle()
    now = 100

    def advance(delay):
        nonlocal now
        now += delay

    prepare.time.sleep.side_effect = advance
    with pytest.raises(DeadlineExceededError):
        _dispatch(pre_submit=lambda: remaining_seconds("1970-01-01T00:01:41Z", now=now))
    init_client.invoke.assert_called_once()


@pytest.mark.parametrize("failure", [
    _throttle(status=500), _throttle(code="ServiceException", status=503),
    _throttle(code="ThrottlingException"), _throttle(retries=1),
    ReadTimeoutError(endpoint_url="https://example.invalid"),
    ConnectionClosedError(endpoint_url="https://example.invalid"),
    {"FunctionError": "Unhandled", "Payload": io.BytesIO(b'{"status":"ok","trigger_id":"run"}')},
    {"Payload": io.BytesIO(b'{"status":"error","error":"TooManyRequestsException"}')},
    {"Payload": io.BytesIO(b'broken')},
])
def test_throttle_then_uncertain_or_handler_failure_stops_dispatch(init_client, failure):
    init_client.invoke.side_effect = [_throttle(), failure]
    with pytest.raises(type(failure) if isinstance(failure, Exception) else EngineAckError):
        _dispatch()
    assert init_client.invoke.call_count == 2


def test_response_stream_error_is_not_a_rejected_invoke(init_client):
    stream = Mock()
    stream.read.side_effect = _throttle()
    init_client.invoke.return_value = {"Payload": stream}
    with pytest.raises(EngineAckError):
        _dispatch()
    init_client.invoke.assert_called_once()


def test_init_server_error_cannot_authorize_a_credential_retry(init_client):
    init_client.invoke.side_effect = _throttle(code="ExpiredToken", status=500)
    with pytest.raises(EngineAckError):
        _dispatch()
    init_client.invoke.assert_called_once()


def test_mutation_throttle_never_enters_read_init_retry(monkeypatch):
    submit = Mock(side_effect=_throttle(operation="StartExecution"))
    monkeypatch.setattr(prepare, "time", Mock())
    with pytest.raises(ClientError):
        prepare_and_submit(
            payload={"trigger_id": "run"}, secrets={}, encrypt=lambda p: p,
            package=lambda p: p, upload=lambda _: None, submit=submit,
        )
    submit.assert_called_once()
    prepare.time.sleep.assert_not_called()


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
