# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Lambda that ends a folder's wait when its done marker lands in S3."""
from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.execution_id import compose_execution_id
from src.platform.aws import engine
from src.services.run_folder import wake

_EXEC_ID = compose_execution_id("1787690005089.c7ac9302", "terraform/app", 0)


class _Table:
    def __init__(self, rows: dict[str, str]) -> None:
        self.rows = rows
        self.reads: list[dict[str, Any]] = []

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        self.reads.append(kwargs)
        token = self.rows.get(kwargs["Key"]["pk"]["S"])
        return {"Item": {**kwargs["Key"], "task_token": {"S": token}}} if token else {}


class _StepFunctions:
    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, str]] = []

    def send_task_success(self, **kwargs: str) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "stub"}}, "SendTaskSuccess")
        return {}


def _stub(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, str], error: str | None = None
) -> tuple[_Table, _StepFunctions]:
    table, sfn = _Table(rows), _StepFunctions(error)
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "openci-tf-run-registry")
    monkeypatch.setattr(wake, "dynamo_client", lambda: table)
    monkeypatch.setattr(engine, "_stepfunctions_client", lambda: sfn)
    return table, sfn


def _event(*keys: str) -> dict[str, Any]:
    return {
        "Records": [
            {"eventName": "ObjectCreated:Put", "s3": {"bucket": {"name": "done"}, "object": {"key": key}}}
            for key in keys
        ]
    }


def test_event_wakes_the_task_of_its_execution(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    table, sfn = _stub(monkeypatch, {f"wake#{_EXEC_ID}": "token-1"})
    wake.handler(_event(f"{_EXEC_ID}/done"), object())
    assert table.reads == [
        {
            "TableName": "openci-tf-run-registry",
            "Key": {"pk": {"S": f"wake#{_EXEC_ID}"}, "sk": {"S": "meta"}},
            "ConsistentRead": True,
        }
    ]
    assert sfn.calls == [{"taskToken": "token-1", "output": "{}"}]
    assert capfd.readouterr() == ("", "")


def test_url_encoded_key_is_decoded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _table, sfn = _stub(monkeypatch, {"wake#run a+b%20.0": "token-1"})
    wake.handler(_event("run+a%2Bb%2520.0/done"), object())
    assert [call["taskToken"] for call in sfn.calls] == ["token-1"]


def test_each_record_wakes_its_own_task(monkeypatch: pytest.MonkeyPatch) -> None:
    _table, sfn = _stub(monkeypatch, {"wake#run.a.0": "token-a", "wake#run.b.0": "token-b"})
    wake.handler(_event("run.a.0/done", "run.b.0/done"), object())
    assert [call["taskToken"] for call in sfn.calls] == ["token-a", "token-b"]


@pytest.mark.parametrize(
    "event",
    [
        {"Service": "Amazon S3", "Event": "s3:TestEvent", "Bucket": "done"},
        _event("run.a.0/other"),
        _event("run.a.0/nested/done"),
        _event("/done"),
        _event("done"),
    ],
    ids=["s3-test-event", "other-name", "nested", "no-execution", "bare"],
)
def test_other_events_read_nothing(monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]) -> None:
    table, sfn = _stub(monkeypatch, {"wake#run.a.0": "token-a"})
    wake.handler(event, object())
    assert (table.reads, sfn.calls) == ([], [])


def test_missing_row_is_normal(monkeypatch: pytest.MonkeyPatch) -> None:
    table, sfn = _stub(monkeypatch, {})
    wake.handler(_event("run.a.0/done"), object())
    assert len(table.reads) == 1
    assert sfn.calls == []


@pytest.mark.parametrize("code", ["TaskDoesNotExist", "TaskTimedOut"])
def test_closed_or_timed_out_token_is_normal(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], code: str
) -> None:
    """A second delivery of one event finds a closed token too."""
    _table, sfn = _stub(monkeypatch, {"wake#run.a.0": "token-a"}, error=code)
    wake.handler(_event("run.a.0/done", "run.a.0/done"), object())
    assert len(sfn.calls) == 2
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize("code", ["AccessDeniedException", "InvalidToken", "ThrottlingException"])
def test_other_aws_error_is_raised(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    _stub(monkeypatch, {"wake#run.a.0": "token-a"}, error=code)
    with pytest.raises(ClientError, match=code):
        wake.handler(_event("run.a.0/done"), object())
