# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a credential retry records before the folder is submitted again."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from src.domain.engine import run_artifact_layout
from src.platform.aws import run_registry
from src.platform.aws.run_registry import _shared
from src.services.run_folder import persist_retry_attempt

_RUN_ID = "r" * 32
_COMPOSED_EXECUTION_ID = f"{_RUN_ID}.d6f1589f8762.0"


def _state(**overrides: Any) -> dict[str, Any]:
    state = {
        "run_id": _RUN_ID,
        "folder": "infra/a",
        "action": "plan",
        "account_id": "123456789012",
        "attempt": 0,
        "budget": 740,
        "deadline_at": "2027-01-15T08:30:00Z",
        "step_index": 0,
        "folder_config": {"account_alias": "target"},
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "rules_commit": None,
        "rules_tree": None,
        "error": {"Error": "CredentialExpiredError", "Cause": "expired"},
    }
    state.update(overrides)
    return state


def _refuse_aws(*args: Any, **_kwargs: Any) -> None:
    raise AssertionError(f"a credential retry must not call AWS: {args}")


@pytest.mark.parametrize(
    ("event", "execution_id", "submitted_at"),
    [
        pytest.param(
            {"event": _state(), "execution_started_at": "2027-01-15T08:00:00Z"},
            None,
            "2027-01-15T08:00:00Z",
            id="expired-in-prepare",
        ),
        pytest.param(
            {
                "event": _state(
                    result={
                        "attempt": 0,
                        "exec_id": "engine-execution-1",
                        "submitted_at": 1_800_000_000.0,
                    }
                ),
                "execution_started_at": "2027-01-15T08:00:00Z",
            },
            "engine-execution-1",
            1_800_000_000.0,
            id="expired-after-submit",
        ),
    ],
)
def test_retry_handler_writes_no_manifest_and_pins_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, Any],
    execution_id: str | None,
    submitted_at: object,
) -> None:
    attempts: list[dict[str, Any]] = []
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp-bucket")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done-bucket")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "package-bucket")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("LANE_MODE", "read")
    # No S3 write, and no second registry write besides the one captured below.
    monkeypatch.setattr(boto3, "client", _refuse_aws)
    monkeypatch.setattr(boto3, "resource", _refuse_aws)
    monkeypatch.setattr(
        persist_retry_attempt,
        "put_folder_attempt",
        lambda **kwargs: attempts.append(kwargs),
    )

    returned = persist_retry_attempt.handler(event, object())

    assert attempts == [
        {
            "run_id": _RUN_ID,
            "folder": "infra/a",
            "account_id": "123456789012",
            "execution_id": execution_id or _COMPOSED_EXECUTION_ID,
            "attempt": 0,
            "step_index": 1,
            "status": "failed",
            "manifest_s3_uri": None,
            "manifest_sha256": None,
            "outcome": {
                "succeeded": False,
                "error": "credential expired before retry",
                "credential_expired": True,
            },
            "deadline_at": "2027-01-15T08:30:00Z",
        }
    ]
    expected = _state(attempt=1, execution_id=f"{_RUN_ID}.d6f1589f8762.1", submitted_at=submitted_at)
    del expected["error"]
    assert returned == expected


@pytest.mark.parametrize("step_index", [-1, 20, True, "1"])
def test_retry_rejects_invalid_step_before_writing(monkeypatch, step_index):
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(persist_retry_attempt, "put_folder_attempt", _refuse_aws)
    event = {"event": _state(step_index=step_index), "execution_started_at": "2027-01-15T08:00:00Z"}
    with pytest.raises(ValueError, match="step_index"):
        persist_retry_attempt.handler(event, None)


@pytest.fixture(scope="module")
def retry_policy(tmp_path_factory):
    """Evaluate the retry role's actual policy with fixed local ARN components."""
    directory = tmp_path_factory.mktemp("retry_policy")
    source = Path("infra/deploy/modules/run_folder/iam.tf").read_text()
    block = source.split('resource "aws_iam_role_policy" "persist_retry_attempt" {')[1].split("\n}")[0]
    assert 'aws_iam_role.lambda["persist-retry-attempt"].id' in block
    policy = block.split("policy = ")[1]
    policy = policy.replace("${data.aws_region.current.name}", "us-east-1")
    policy = policy.replace("${data.aws_caller_identity.current.account_id}", "123456789012")
    policy = policy.replace("${var.project_name}", "project")
    (directory / "main.tf").write_text("locals {\n  policy = " + policy + "\n}")
    output = subprocess.check_output(
        ["terraform", "console", "-no-color"], cwd=directory, text=True, input="local.policy\n"
    )
    return json.loads(json.loads(output))["Statement"]


@pytest.mark.parametrize("action", ["apply", "destroy", "plan", "plan_destroy", "report", "drift"])
def test_retry_policy_covers_actual_handler_lookup_and_write(monkeypatch, retry_policy, action):
    run_id = "1700000000400.deadbeef"
    table = "project-run-registry"
    arn = f"arn:aws:dynamodb:us-east-1:123456789012:table/{table}"
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", table)
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(run_artifact_layout, "get_run", run_registry.get_run)
    grants = [s for s in retry_policy if s["Effect"] == "Allow" and s["Resource"] == arn]
    writes = []
    deny_read = True

    class Registry:
        name = table

        def get_item(self, *, Key, ConsistentRead):
            assert ConsistentRead and Key == {"pk": f"run#{run_id}", "sk": "meta"}
            reads = [s for s in grants if "dynamodb:GetItem" in s["Action"]]
            if deny_read or not reads:
                raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
            assert reads[0]["Condition"] == {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["run#*"]}}
            return {"Item": {"expire_ttl": 4102444800, "notification_target": {"type": "github_pr", "pr_number": 9}}}

    def transact(*, transact_items):
        for entry, operation in zip(transact_items, ["Put", "Update"], strict=True):
            assert any(f"dynamodb:{operation}Item" in s["Action"] for s in grants)
            assert entry[operation]["TableName"] == table
        writes.append(transact_items[0]["Put"]["Item"])

    monkeypatch.setattr(_shared, "dynamo_table", lambda name: Registry())
    monkeypatch.setattr(_shared, "transact_write_items", transact)
    state = _state(action=action, run_id=run_id)
    if action in {"apply", "destroy"}:
        state["source_plan_run_id"] = "plan-run"
    event = {"event": state, "execution_started_at": "2027-01-15T08:00:00Z"}
    with pytest.raises(run_registry.RunRegistryError, match="AccessDenied"):
        persist_retry_attempt.handler(event, None)
    assert not writes
    deny_read = False
    returned = persist_retry_attempt.handler(event, None)
    assert returned["attempt"] == 1 and returned["deadline_at"] == state["deadline_at"]
    assert len(writes) == 1 and writes[0]["attempt"] == 0
    assert writes[0]["outcome"]["credential_expired"] is True
