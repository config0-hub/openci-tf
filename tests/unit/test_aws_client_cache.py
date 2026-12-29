# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which AWS clients a Lambda keeps between calls, and which it never keeps."""

from __future__ import annotations

import io
from unittest.mock import MagicMock

import boto3
import pytest

from src.platform.aws import audit_lock, dynamo, dynamo_resource, engine, s3, ssm, sts

ACK = b'{"status": "ok", "trigger_id": "run"}'


class _Aws:
    """Stands in for boto3 and notes every client and resource that is built."""

    def __init__(self) -> None:
        self.builds: list[tuple[str, dict]] = []
        self.tables: list[str] = []

    def client(self, service: str, **kwargs) -> MagicMock:
        self.builds.append((service, kwargs))
        client = MagicMock()
        client.invoke.side_effect = lambda **_: {"Payload": io.BytesIO(ACK)}
        account = kwargs.get("aws_access_key_id", "lambda-role")
        client.get_caller_identity.return_value = {"Account": account}
        return client

    def resource(self, service: str, **kwargs) -> MagicMock:
        self.builds.append((f"{service} resource", kwargs))
        resource = MagicMock()
        resource.Table.side_effect = lambda name: self.tables.append(name) or MagicMock()
        return resource


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    monkeypatch.setattr(boto3, "client", fake.client)
    monkeypatch.setattr(boto3, "resource", fake.resource)
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    return fake


@pytest.mark.parametrize(
    ("calls", "build"),
    [
        pytest.param(
            [lambda: s3.head_object("b", "k"), lambda: s3.upload_file("f", "b", "k")],
            ("s3", {"config": s3._S3_RETRY_CONFIG}),
            id="s3",
        ),
        pytest.param(
            [lambda: s3.presign_get("b", "k", 60), lambda: s3.presign_put("b", "k", 60)],
            ("s3", {"config": s3._PRESIGN_CONFIG}),
            id="s3-presign",
        ),
        pytest.param([lambda: ssm.get_parameter("/p")] * 2, ("ssm", {}), id="ssm"),
        pytest.param(
            [lambda: sts.assume_role("arn"), lambda: sts.get_caller_account_id()],
            ("sts", {}),
            id="sts",
        ),
        pytest.param(
            [
                lambda: dynamo.get_account_alias("alias", "settings"),
                lambda: dynamo_resource.dynamo_table("runs"),
                audit_lock.locks_table,
            ],
            ("dynamodb resource", {}),
            id="dynamodb-resource",
        ),
        pytest.param([dynamo_resource.dynamo_client] * 2, ("dynamodb", {}), id="dynamodb"),
        pytest.param(
            [lambda: engine.invoke_init_job("init", {"trigger_id": "run"})] * 2,
            ("lambda", {"config": engine._INIT_CONFIG}),
            id="lambda",
        ),
        pytest.param(
            [lambda: engine.resolve_codebuild_build_id("worker", "run", max_attempts=1, sleep_seconds=0)] * 2,
            ("codebuild", {}),
            id="codebuild",
        ),
        pytest.param(
            [lambda: engine.start_codebuild_execution("arn", {"trigger_id": "run", "timeout_seconds": 60})] * 2,
            ("stepfunctions", {}),
            id="stepfunctions",
        ),
    ],
)
def test_default_clients_are_built_once(aws: _Aws, calls: list, build: tuple[str, dict]) -> None:
    for call in calls:
        call()

    assert aws.builds == [build]
    if build[0] == "dynamodb resource":
        # The resource is kept. The table object is not.
        assert aws.tables == ["settings", "runs", "locks"]


def test_client_with_passed_credentials_is_never_cached(aws: _Aws) -> None:
    def credentials(name: str) -> dict[str, str]:
        return {
            "AWS_ACCESS_KEY_ID": name,
            "AWS_SECRET_ACCESS_KEY": "secret",
            "AWS_SESSION_TOKEN": "session",
        }

    assert sts.get_caller_account_id() == "lambda-role"
    for name in ("target-a", "target-b", "target-a"):
        assert sts.get_caller_account_id(credentials(name)) == name

    assert [kwargs.get("aws_access_key_id") for _, kwargs in aws.builds] == [
        None,
        "target-a",
        "target-b",
        "target-a",
    ]
