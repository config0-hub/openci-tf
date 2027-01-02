# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The run row that a new run writes, and the ARN of an execution that exists."""
from __future__ import annotations

import json
import time
from typing import Any

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from src.domain.run.request import NotificationTarget, RunRequest, build_run_request
from src.services.orchestration.start_run import start_run_from_request
from src.services.webhook.run_request import github_run_request

_NOW = 1_800_000_000
_NOW_WITH_FRACTION = 1_800_000_000.5
_COMMIT = "a" * 40
_STATE_MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:openci-tf"
_EXECUTION_PREFIX = "arn:aws:states:us-east-1:123456789012:execution:openci-tf"
_APPLY_RUN_ID = "1800000000500.9f72d5de"
_PLAN_RUN_ID = "1800000000500.782994e3"


class _Table:
    """The settings table and the run registry table, in memory."""

    def __init__(self, aws: "_Aws", name: str) -> None:
        self.aws = aws
        self.name = name

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        item = self.aws.rows.get((self.name, Key["pk"], Key["sk"]))
        return {} if item is None else {"Item": dict(item)}

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        self.aws.updates.append(kwargs)
        return {}


class _Aws:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []
        self.started: list[dict[str, Any]] = []
        self.existing_execution = False

    def resource(self, service: str, **_kwargs: Any) -> Any:
        assert service == "dynamodb"
        return self

    def Table(self, name: str) -> _Table:
        return _Table(self, name)

    def client(self, service: str, **_kwargs: Any) -> Any:
        assert service in {"dynamodb", "stepfunctions"}
        return self

    def transact_write_items(self, *, TransactItems: list[dict[str, Any]]) -> None:
        decode = TypeDeserializer().deserialize
        for operation in TransactItems:
            put = operation["Put"]
            item = {key: decode(value) for key, value in put["Item"].items()}
            self.rows[(put["TableName"], item["pk"], item["sk"])] = item

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(kwargs)
        if self.existing_execution:
            raise ClientError(
                {"Error": {"Code": "ExecutionAlreadyExists", "Message": "exists"}},
                "StartExecution",
            )
        return {"executionArn": f"{_EXECUTION_PREFIX}:{kwargs['name']}"}

    def describe_execution(self, *, executionArn: str) -> dict[str, Any]:
        return {"executionArn": executionArn, "status": "RUNNING"}

    def run_row(self, run_id: str) -> dict[str, Any]:
        return self.rows[("registry", f"run#{run_id}", "meta")]

    def attached_arns(self) -> list[str]:
        return [
            update["ExpressionAttributeValues"][":arn"]
            for update in self.updates
            if ":arn" in update["ExpressionAttributeValues"]
        ]


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    fake.rows[("openci-tf-settings", "repo", "trigger-1")] = {
        "pk": "repo",
        "sk": "trigger-1",
        "repo_name": "org/repo",
        "git_url": "https://github.com/org/repo.git",
        "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
    }
    monkeypatch.setattr(boto3, "resource", fake.resource)
    monkeypatch.setattr(boto3, "client", fake.client)
    monkeypatch.setattr(time, "time", lambda: _NOW_WITH_FRACTION)
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.delenv("RUN_HISTORY_RETENTION_DAYS", raising=False)
    monkeypatch.setenv("STEP_FUNCTION_ARN", _STATE_MACHINE)
    monkeypatch.setenv("PLAN_STEP_FUNCTION_ARN", _STATE_MACHINE)
    monkeypatch.setenv("APPLY_REQUEST_STEP_FUNCTION_ARN", _STATE_MACHINE)
    return fake


def _pipeline_command() -> RunRequest:
    return github_run_request(
        {
            "trigger_id": "trigger-1",
            "commit_hash": _COMMIT,
            "pr_number": 7,
            "comment_id": 4242,
            "event_type": "issue_comment",
            "username": "octocat",
            "comment_body": "tf apply pipeline proj1 step 2",
        },
        action="apply",
        folders=[],
        all_flag=False,
        affected_flag=False,
        delivery_id="delivery-1",
        intent_create=True,
        pipeline="proj1",
        pipeline_step=2,
    )


def _api_request() -> RunRequest:
    return build_run_request(
        trigger_id="trigger-1",
        commit_hash=_COMMIT,
        action="plan",
        folder_mode="explicit",
        folders=["infra/a"],
        idempotency_key="api-key-1",
        notification_target=NotificationTarget("registry"),
        ingress_source="api",
    )


def test_run_row_for_pipeline_command(aws: _Aws) -> None:
    assert start_run_from_request(_pipeline_command()) == (_APPLY_RUN_ID, True)

    assert aws.run_row(_APPLY_RUN_ID) == {
        "pk": f"run#{_APPLY_RUN_ID}",
        "sk": "meta",
        "gsi1pk": "repo#trigger-1",
        "gsi1sk": f"00000000001800000000#{_APPLY_RUN_ID}",
        "run_id": _APPLY_RUN_ID,
        "trigger_id": "trigger-1",
        "repo_name": "org/repo",
        "commit_hash": _COMMIT,
        "action": "apply",
        "ingress_source": "github",
        "notification_target": {"type": "github_pr", "pr_number": 7},
        "idempotency_key": "delivery-1",
        "request_fingerprint": "446fb0671c6b911cd0c95a13c97cc38e8e21e51075d19e9331282b2dffdb326f",
        "status": "accepted",
        "status_rank": 0,
        "created_at": _NOW,
        "updated_at": _NOW,
        "expire_ttl": _NOW + 90 * 86_400,
        "outer_state_machine_arn": _STATE_MACHINE,
        "pipeline": "proj1",
        "pipeline_step": 2,
        "command_comment_id": 4242,
        "requested_by": "octocat",
        "request_source": "comment",
    }


def test_run_row_for_api_run(aws: _Aws) -> None:
    assert start_run_from_request(_api_request()) == (_PLAN_RUN_ID, True)

    assert aws.run_row(_PLAN_RUN_ID) == {
        "pk": f"run#{_PLAN_RUN_ID}",
        "sk": "meta",
        "gsi1pk": "repo#trigger-1",
        "gsi1sk": f"00000000001800000000#{_PLAN_RUN_ID}",
        "run_id": _PLAN_RUN_ID,
        "trigger_id": "trigger-1",
        "repo_name": "org/repo",
        "commit_hash": _COMMIT,
        "action": "plan",
        "ingress_source": "api",
        "notification_target": {"type": "registry"},
        "idempotency_key": "api-key-1",
        "request_fingerprint": "61702276a3767f9332a8f34701202692b9d15925ed21c257786d46cec9991005",
        "status": "accepted",
        "status_rank": 0,
        "created_at": _NOW,
        "updated_at": _NOW,
        "expire_ttl": _NOW + 90 * 86_400,
        "outer_state_machine_arn": _STATE_MACHINE,
    }


def test_execution_already_exists_returns_the_same_arn(aws: _Aws) -> None:
    start_run_from_request(_api_request())
    first = aws.attached_arns()

    # The start succeeded, but the ARN never reached the row: the retry of the
    # same request finds the execution that is already there.
    aws.updates.clear()
    aws.existing_execution = True
    assert start_run_from_request(_api_request()) == (_PLAN_RUN_ID, False)

    assert first == [f"{_EXECUTION_PREFIX}:{_PLAN_RUN_ID}"]
    assert aws.attached_arns() == first
    assert [start["name"] for start in aws.started] == [_PLAN_RUN_ID, _PLAN_RUN_ID]
    assert aws.started[0]["stateMachineArn"] == _STATE_MACHINE
    assert json.loads(aws.started[0]["input"])["run_id"] == _PLAN_RUN_ID
