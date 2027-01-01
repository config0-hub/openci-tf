# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Folder attempt transaction adapter tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.core.terminal_evidence import MAX_TERMINAL_EVIDENCE_TEXT_CHARS
from src.platform.aws.dynamo_transactions import transact_write_items
from src.platform.aws.run_registry.keys import (
    folder_attempt_sk,
    folder_summary_sk,
    run_pk,
)
from src.platform.aws.run_registry import get_folder_attempt, put_folder_attempt


@patch("src.platform.aws.dynamo_transactions.dynamo_client")
@patch("src.platform.aws.run_registry._shared._table")
def test_put_folder_attempt_serializes_update_key(mock_table, mock_client):
    table = MagicMock()
    table.name = "registry"
    client = MagicMock()
    mock_table.return_value = table
    mock_client.return_value = client

    put_folder_attempt(
        run_id="run-1",
        folder="infra/a",
        account_id="123456789012",
        execution_id="exec-1",
        attempt=0,
        status="failed",
        manifest_s3_uri="s3://tmp/exec-1/manifest.json",
        manifest_sha256="a" * 64,
        outcome={"succeeded": False, "error": "boom"},
        drift_detected=True,
        step_index=3,
    )

    client.transact_write_items.assert_called_once()
    items = client.transact_write_items.call_args.kwargs["TransactItems"]
    update = items[1]["Update"]
    expressions = update["UpdateExpression"] + " " + update["ConditionExpression"]
    for value_name in update["ExpressionAttributeValues"]:
        assert value_name in expressions
    assert ":exec_match" not in update["ExpressionAttributeValues"]
    assert update["ExpressionAttributeValues"][":drift_detected"]["BOOL"] is True
    assert update["ExpressionAttributeValues"][":step_index"]["N"] == "3"
    assert items[0]["Put"]["Item"]["drift_detected"]["BOOL"] is True
    assert items[0]["Put"]["Item"]["step_index"]["N"] == "3"
    key = update["Key"]
    assert key["pk"]["S"] == run_pk("run-1")
    assert key["sk"]["S"] == folder_summary_sk("infra/a")
    assert "Item" not in items[0]["Put"] or isinstance(
        items[0]["Put"]["Item"]["pk"], dict
    )


@patch("src.platform.aws.run_registry._shared.transact_write_items")
@patch("src.platform.aws.run_registry._shared._table")
def test_checks_follow_the_winning_attempt_and_clear_on_replacement(table, transact):
    table.return_value.name = "registry"
    checks = [{"kind": "opa", "name": "tags", "status": "deny", "message": "Missing tag.", "rules_commit": "d" * 40}]
    for attempt, result in enumerate((checks, None)):
        put_folder_attempt(run_id="run", folder="infra/a", account_id="998038917735", execution_id=f"exec-{attempt}",
                           attempt=attempt, status="failed", checks=result)
        put, update = transact.call_args.kwargs["transact_items"]
        assert put["Put"]["Item"].get("checks") == result
        assert update["Update"]["ExpressionAttributeValues"].get(":checks") == result
        assert ":attempt > #attempt" in update["Update"]["ConditionExpression"]
        assert ("REMOVE #checks" in update["Update"]["UpdateExpression"]) == (result is None)


@patch("src.platform.aws.run_registry._shared.transact_write_items")
@patch("src.platform.aws.run_registry._shared._table")
def test_summary_row_keeps_the_bounded_redacted_error(table, transact):
    table.return_value.name = "registry"
    put_folder_attempt(
        run_id="run",
        folder="infra/a",
        account_id="123456789012",
        execution_id="exec-0",
        attempt=0,
        status="failed",
        outcome={
            "succeeded": False,
            "error": "init failed: password=hunter2 " + "x" * 1000,
            "credential_expired": True,
        },
    )
    put, update = transact.call_args.kwargs["transact_items"]
    summary = update["Update"]
    stored = summary["ExpressionAttributeValues"][":outcome"]
    assert set(stored) == {"error"}
    assert stored["error"].startswith("init failed: password=*** xxx")
    assert "hunter2" not in stored["error"]
    assert len(stored["error"]) <= MAX_TERMINAL_EVIDENCE_TEXT_CHARS
    assert stored["error"] == put["Put"]["Item"]["outcome"]["error"]
    assert "#outcome = :outcome" in summary["UpdateExpression"]
    assert summary["ExpressionAttributeNames"]["#outcome"] == "outcome"


@patch("src.platform.aws.run_registry._shared.transact_write_items")
@patch("src.platform.aws.run_registry._shared._table")
def test_a_later_attempt_clears_the_old_error(table, transact):
    table.return_value.name = "registry"
    checks = [{"kind": "opa", "name": "tags", "status": "pass", "message": "ok", "rules_commit": "d" * 40}]
    attempts = (
        ("failed", {"succeeded": False, "error": "token expired"}, None, " REMOVE #checks"),
        ("succeeded", {"succeeded": True}, None, " REMOVE #checks, #outcome"),
        ("succeeded", {"succeeded": True}, checks, " REMOVE #outcome"),
        ("failed", None, checks, " REMOVE #outcome"),
        ("failed", {"succeeded": False, "error": "denied"}, checks, ""),
    )
    for attempt, (status, outcome, result, removed) in enumerate(attempts):
        put_folder_attempt(
            run_id="run",
            folder="infra/a",
            account_id="123456789012",
            execution_id=f"exec-{attempt}",
            attempt=attempt,
            status=status,
            outcome=outcome,
            checks=result,
        )
        summary = transact.call_args.kwargs["transact_items"][1]["Update"]
        expression = summary["UpdateExpression"]
        _, clause, names = expression.partition(" REMOVE ")
        plan_fields = ", plan_counts, resource_changes, resource_changes_truncated, apply_result, failure_details"
        assert clause + names == (removed or " REMOVE ") + plan_fields.removeprefix("" if removed else ", ")
        error = (outcome or {}).get("error")
        assert summary["ExpressionAttributeValues"].get(":outcome") == (
            {"error": error} if error else None
        )
        assert ("#outcome = :outcome" in expression) == bool(error)
        assert ":attempt > #attempt" in summary["ConditionExpression"]


def test_put_folder_attempt_rejects_out_of_bounds_step_index():
    with pytest.raises(ValueError, match="step_index"):
        put_folder_attempt(
            run_id="run-1",
            folder="infra/a",
            account_id="123456789012",
            execution_id="exec-1",
            attempt=0,
            status="failed",
            step_index=21,
        )


@patch("src.platform.aws.run_registry._shared._table")
def test_get_folder_attempt_reads_exact_attempt_consistently(mock_table):
    table = MagicMock()
    table.get_item.return_value = {
        "Item": {
            "pk": run_pk("run-1"),
            "sk": folder_attempt_sk("infra/a", 2),
            "execution_id": "exec-2",
            "expire_ttl": 9999999999,
        }
    }
    mock_table.return_value = table

    result = get_folder_attempt("run-1", "infra/a", 2)

    assert result is not None and result["execution_id"] == "exec-2"
    table.get_item.assert_called_once_with(
        Key={"pk": run_pk("run-1"), "sk": folder_attempt_sk("infra/a", 2)},
        ConsistentRead=True,
    )


def test_transact_write_items_serializes_key_directly():
    client = MagicMock()
    with patch("src.platform.aws.dynamo_transactions.dynamo_client", return_value=client):
        transact_write_items(
            transact_items=[
                {
                    "Update": {
                        "TableName": "registry",
                        "Key": {"pk": "run#1", "sk": "folder#infra"},
                        "UpdateExpression": "SET #status = :status",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {":status": "failed"},
                    }
                }
            ],
        )
    encoded = client.transact_write_items.call_args.kwargs["TransactItems"][0][
        "Update"
    ]["Key"]
    assert encoded["pk"]["S"] == "run#1"
    assert encoded["sk"]["S"] == "folder#infra"


def test_transact_write_items_serializes_int_condition_value_once():
    client = MagicMock()
    now = 1_700_000_000
    with patch("src.platform.aws.dynamo_transactions.dynamo_client", return_value=client):
        transact_write_items(
            transact_items=[
                {
                    "Put": {
                        "TableName": "locks",
                        "Item": {"pk": "lock", "sk": "org/repo/infra"},
                        "ConditionExpression": "attribute_not_exists(pk) OR expires_at < :now",
                        "ExpressionAttributeValues": {":now": now},
                    }
                }
            ],
        )
    values = client.transact_write_items.call_args.kwargs["TransactItems"][0]["Put"][
        "ExpressionAttributeValues"
    ]
    assert values[":now"] == {"N": str(now)}


@patch("src.platform.aws.dynamo_transactions.dynamo_client")
def test_run_lock_acquire_builds_single_serialized_now(mock_client):
    client = MagicMock()
    mock_client.return_value = client
    table = MagicMock()
    table.name = "locks"
    now = 1_700_000_000
    from src.domain.locks import run_lock

    run_lock.acquire(
        table,
        "org/repo",
        "infra/a",
        "exec-1",
        now,
        3600,
        "run-1",
        "2999-01-01T00:00:00Z",
    )
    values = client.transact_write_items.call_args.kwargs["TransactItems"][0]["Put"][
        "ExpressionAttributeValues"
    ]
    assert values[":now"] == {"N": str(now)}
