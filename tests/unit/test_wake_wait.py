# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The wait between two looks for the done marker, and what may end it early."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

import pytest

from src.domain.deadlines import deadline_epoch
from src.domain.engine.execution_id import compose_execution_id
from src.services.run_folder import poll_done, wake
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition

_LANES = ("read", "apply", "destroy")
_DEADLINE = "2099-01-01T00:00:00Z"
_MODULES = Path(__file__).resolve().parents[2] / "infra/deploy/modules"
_WAKE_TF = (_MODULES / "openci_tf/wake.tf").read_text(encoding="utf-8")
_RUN_FOLDER_IAM = (_MODULES / "run_folder/iam.tf").read_text(encoding="utf-8")
_RUN_FOLDER_SFN = (_MODULES / "run_folder/step_function.tf").read_text(encoding="utf-8")
_WAKE_FIELDS = ("exec_id", "poll_seconds", "wake_expire_ttl")


def _pending_state(
    monkeypatch: pytest.MonkeyPatch, *, folder: str = "app", attempt: int = 0
) -> dict[str, Any]:
    """The state after ProbeDone found no marker, with the probe's real answer."""
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", lambda *_args: (None, None))
    state = {
        "run_id": "run",
        "folder": folder,
        "attempt": attempt,
        "deadline_at": _DEADLINE,
        "result": {
            "exec_id": compose_execution_id("run", folder, attempt),
            "attempt": attempt,
            "submitted_at": 1_700_000_000.0,
        },
    }
    return {**state, "probe": poll_done.handler(state, object())}


def _lookup(state: dict[str, Any], path: str) -> tuple[bool, Any]:
    value: Any = state
    for name in path.removeprefix("$.").split("."):
        if not isinstance(value, dict) or name not in value:
            return False, None
        value = value[name]
    return True, value


def _matches(rule: dict[str, Any], state: dict[str, Any]) -> bool:
    if "And" in rule:
        return all(_matches(check, state) for check in rule["And"])
    present, value = _lookup(state, rule["Variable"])
    if "IsPresent" in rule:
        return present is rule["IsPresent"]
    assert present, f"{rule['Variable']} is read without a value"
    if "StringEquals" in rule:
        return value == rule["StringEquals"]
    if "BooleanEquals" in rule:
        return value is rule["BooleanEquals"]
    return value < rule["NumericLessThan"]


def _resolve(value: Any, state: dict[str, Any], token: str) -> Any:
    """Resolve the task parameters. A missing path fails, as it ends a real run."""
    if not isinstance(value, dict):
        return value
    resolved = {}
    for name, item in value.items():
        if not name.endswith(".$"):
            resolved[name] = _resolve(item, state, token)
            continue
        if item == "$$.Task.Token":
            resolved[name[:-2]] = token
            continue
        formatted = re.fullmatch(r"States\.Format\('([^']*)\{\}', (\$\.[\w.]+)\)", item)
        present, found = _lookup(state, formatted.group(2) if formatted else item)
        assert present, f"{item} has no value"
        resolved[name[:-2]] = f"{formatted.group(1)}{found}" if formatted else found
    return resolved


def _put_item(definition: dict[str, Any], state: dict[str, Any], token: str = "token") -> dict[str, Any]:
    return _resolve(definition["States"]["WaitForWake"]["Parameters"], state, token)


def _walk(
    definition: dict[str, Any], state: dict[str, Any], wake_error: str | None
) -> tuple[list[str], dict[str, Any]]:
    """Follow the graph from the routing of a probe answer to the next probe."""
    path, name = [], "RouteProbeOutcome"
    while name != "ProbeDone":
        assert len(path) < 5, f"no probe after {path}"
        path.append(name)
        step = definition["States"][name]
        if step["Type"] == "Choice":
            name = next(
                (rule["Next"] for rule in step["Choices"] if _matches(rule, state)), step["Default"]
            )
            continue
        if step["Type"] == "Wait":
            name = step["Next"]
            continue
        assert name == "WaitForWake", f"unexpected task {name}"
        _put_item(definition, state)
        present, seconds = _lookup(state, step["TimeoutSecondsPath"])
        assert present and type(seconds) is int and seconds > 0
        ending = step
        if wake_error is not None:
            ending = next(
                catch
                for catch in step["Catch"]
                if {wake_error, "States.ALL"} & set(catch["ErrorEquals"])
            )
        # A left out ResultPath replaces the state with the result or the error.
        assert "ResultPath" in ending and ending["ResultPath"] is None
        name = ending["Next"]
    return path, state


@pytest.mark.parametrize("lane", _LANES)
@pytest.mark.parametrize(
    ("wake_error", "waits"),
    [
        (None, ["WaitForWake"]),
        ("States.Timeout", ["WaitForWake"]),
        ("States.TaskFailed", ["WaitForWake", "WaitBeforeProbe"]),
        ("DynamoDb.AccessDeniedException", ["WaitForWake", "WaitBeforeProbe"]),
    ],
    ids=["event", "no-event", "task-failed", "write-denied"],
)
def test_every_wait_ends_at_the_next_probe_with_the_same_input(
    monkeypatch: pytest.MonkeyPatch, lane: str, wake_error: str | None, waits: list[str]
) -> None:
    definition = load_rendered_run_folder_definition(lane)
    before = _pending_state(monkeypatch)
    path, after = _walk(definition, copy.deepcopy(before), wake_error)
    assert path == ["RouteProbeOutcome", *waits]
    assert after == before


@pytest.mark.parametrize("lane", _LANES)
@pytest.mark.parametrize("missing", [*_WAKE_FIELDS, "all"])
def test_answer_without_the_new_fields_takes_the_fixed_wait(
    monkeypatch: pytest.MonkeyPatch, lane: str, missing: str
) -> None:
    definition = load_rendered_run_folder_definition(lane)
    before = _pending_state(monkeypatch)
    for name in _WAKE_FIELDS if missing == "all" else (missing,):
        del before["probe"][name]
    path, after = _walk(definition, copy.deepcopy(before), None)
    assert path == ["RouteProbeOutcome", "WaitBeforeProbe"]
    assert after == before


@pytest.mark.parametrize("lane", _LANES)
def test_wait_for_wake_definition(lane: str) -> None:
    states = load_rendered_run_folder_definition(lane)["States"]
    assert states["WaitForWake"] == {
        "Type": "Task",
        "Resource": "arn:aws:states:::aws-sdk:dynamodb:putItem.waitForTaskToken",
        "Parameters": {
            "TableName": "openci-tf-run-registry",
            "Item": {
                "pk": {"S.$": "States.Format('wake#{}', $.probe.exec_id)"},
                "sk": {"S": "meta"},
                "task_token": {"S.$": "$$.Task.Token"},
                "expire_ttl": {"N.$": "$.probe.wake_expire_ttl"},
            },
        },
        "TimeoutSecondsPath": "$.probe.poll_seconds",
        "ResultPath": None,
        "Catch": [
            {"ErrorEquals": ["States.Timeout"], "ResultPath": None, "Next": "ProbeDone"},
            {"ErrorEquals": ["States.ALL"], "ResultPath": None, "Next": "WaitBeforeProbe"},
        ],
        "Next": "ProbeDone",
    }
    assert states["WaitBeforeProbe"] == {"Type": "Wait", "Seconds": 30, "Next": "ProbeDone"}


def test_row_has_the_key_that_the_wake_lambda_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    state = _pending_state(monkeypatch)
    item = _put_item(load_rendered_run_folder_definition("read"), state, "token-1")["Item"]
    reads: list[dict[str, Any]] = []

    class _Table:
        def get_item(self, **kwargs: Any) -> dict[str, Any]:
            reads.append(kwargs)
            return {"Item": item}

    sent: list[str] = []
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "openci-tf-run-registry")
    monkeypatch.setattr(wake, "dynamo_client", _Table)
    monkeypatch.setattr(wake.engine, "wake_waiting_task", sent.append)
    key = f"{state['probe']['exec_id']}/done"
    wake.handler({"Records": [{"s3": {"object": {"key": key}}}]}, object())
    assert reads[0]["Key"] == {"pk": item["pk"], "sk": item["sk"]}
    assert sent == ["token-1"]


def test_row_expires_shortly_after_the_run_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    item = _put_item(
        load_rendered_run_folder_definition("read"), _pending_state(monkeypatch)
    )["Item"]
    assert item["expire_ttl"] == {"N": str(deadline_epoch(_DEADLINE) + 300)}
    assert set(item) == {"pk", "sk", "task_token", "expire_ttl"}, "no index key"


def test_folders_and_attempts_never_share_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    definition = load_rendered_run_folder_definition("read")
    keys = {
        _put_item(definition, _pending_state(monkeypatch, folder=folder, attempt=attempt))["Item"]["pk"]["S"]
        for folder in ("app", "db")
        for attempt in (0, 1)
    }
    assert len(keys) == 4


def _block(source: str, kind: str, name: str) -> str:
    match = re.search(rf'resource "{kind}" "{name}" \{{(.*?\n)\}}', source, re.DOTALL)
    assert match is not None, f"missing {kind}.{name}"
    return re.sub(r" +", " ", match.group(1))


def test_workflow_role_may_only_put_items_in_the_run_table() -> None:
    policy = _block(_RUN_FOLDER_IAM, "aws_iam_role_policy", "sfn")
    assert re.findall(r"dynamodb:\w+", policy) == ["dynamodb:PutItem"]
    assert (
        '{ Effect = "Allow", Action = "dynamodb:PutItem", Resource = "arn:aws:dynamodb:'
        "${data.aws_region.current.name}:${data.aws_caller_identity.current.account_id}"
        ':table/${var.project_name}-run-registry" }'
    ) in policy
    assert "depends_on = [aws_iam_role_policy.sfn]" in _block(
        _RUN_FOLDER_SFN, "aws_sfn_state_machine", "this"
    )


def test_wake_role_permissions() -> None:
    policy = _block(_WAKE_TF, "aws_iam_role_policy", "wake")
    assert re.findall(r'"((?:dynamodb|states|logs|s3|kms|lambda):[\w*]+)"', policy) == [
        "dynamodb:GetItem",
        "states:SendTaskSuccess",
        "logs:CreateLogStream",
        "logs:PutLogEvents",
    ]
    assert "Resource = aws_dynamodb_table.run_registry.arn" in policy
    assert 'Resource = "${aws_cloudwatch_log_group.wake.arn}:*"' in policy


def test_wake_lambda_uses_the_product_image_and_the_shared_retention() -> None:
    function = _block(_WAKE_TF, "aws_lambda_function", "wake")
    assert 'function_name = "${var.project_name}-wake"' in function
    assert "image_uri = var.ecr_image_uri" in function
    assert 'command = ["src.services.run_folder.wake.handler"]' in function
    assert "RUN_REGISTRY_TABLE_NAME = aws_dynamodb_table.run_registry.name" in function
    group = _block(_WAKE_TF, "aws_cloudwatch_log_group", "wake")
    assert 'name = "/aws/lambda/${var.project_name}-wake"' in group
    assert "retention_in_days = var.log_retention_days" in group


def test_done_bucket_calls_the_wake_lambda_for_done_markers() -> None:
    permission = _block(_WAKE_TF, "aws_lambda_permission", "wake")
    assert 'action = "lambda:InvokeFunction"' in permission
    assert "function_name = aws_lambda_function.wake.function_name" in permission
    assert 'principal = "s3.amazonaws.com"' in permission
    assert "source_arn = var.done_bucket_arn" in permission
    assert "source_account = local.account_id" in permission
    notification = _block(_WAKE_TF, "aws_s3_bucket_notification", "wake")
    assert "bucket = var.done_bucket_name" in notification
    assert "lambda_function_arn = aws_lambda_function.wake.arn" in notification
    assert 'events = ["s3:ObjectCreated:*"]' in notification
    assert 'filter_suffix = "/done"' in notification


def test_wake_resources_are_created_and_destroyed_in_order() -> None:
    """Terraform destroys in the reverse order of these references."""
    assert "depends_on = [aws_iam_role_policy.wake]" in _block(
        _WAKE_TF, "aws_lambda_function", "wake"
    )
    assert "depends_on = [aws_lambda_permission.wake]" in _block(
        _WAKE_TF, "aws_s3_bucket_notification", "wake"
    )


def test_bucket_has_one_notification_owner() -> None:
    infra = _MODULES.parents[1]
    owners = [
        path.relative_to(infra).as_posix()
        for path in sorted(infra.rglob("*.tf"))
        if ".terraform" not in path.parts
        for _match in re.finditer(r'resource "aws_s3_bucket_notification"', path.read_text("utf-8"))
    ]
    assert owners == ["deploy/modules/openci_tf/wake.tf"]
