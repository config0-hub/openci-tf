# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only view of recorded apply and destroy runs.

Every answer here is an explicit list of fields. The stored rows also hold storage
locations, execution ARNs and idempotency keys, and a new stored field stays
private until it is named here.
"""
from __future__ import annotations

import os
from typing import Any

from src.domain.engine.plan_summary import public_address
from src.domain.run.pr_context import github_pr_number

_RUN_FIELDS = (
    "run_id", "trigger_id", "repo_name", "commit_hash", "action", "status", "created_at", "updated_at", "expire_ttl",
    "requested_by", "confirmed_by", "request_source", "pipeline", "pipeline_step", "step_index", "step_count", "failure",
)
_FOLDER_FIELDS = (
    "run_id", "folder", "folder_id", "account_id", "execution_id", "attempt", "status", "step_index",
    "updated_at", "expire_ttl", "failure_details",
)
_CONFIRMED_MACHINES = {"apply": "APPLY_STEP_FUNCTION_ARN", "destroy": "DESTROY_STEP_FUNCTION_ARN"}


def _started_on(execution_arn: object, machine_variable: str) -> bool:
    machine = os.environ.get(machine_variable, "")
    return bool(machine) and isinstance(execution_arn, str) and execution_arn.startswith(
        machine.replace(":stateMachine:", ":execution:") + ":"
    )


def _phase(record: dict[str, Any]) -> str | None:
    """Tell the run that only asked for a confirmation from the run that a confirmation started.

    Both are stored with the action ``apply`` or ``destroy``. None means the record does not show which it is.
    """
    execution = record.get("sfn_execution_arn")
    if _started_on(execution, _CONFIRMED_MACHINES[record["action"]]) or record.get("confirmed_by"):
        return "confirmation"
    return "request" if _started_on(execution, "STEP_FUNCTION_ARN") else None


def mutation_run(record: dict[str, Any]) -> dict[str, Any]:
    """Return the public fields of one apply or destroy run."""
    view = {name: record[name] for name in _RUN_FIELDS if record.get(name) is not None}
    if number := github_pr_number(record.get("notification_target")):
        view["notification_target"] = {"type": "github_pr", "pr_number": number}
    if phase := _phase(record):
        view["phase"] = phase
    return view


def _counts(value: object, names: tuple[str, ...]) -> dict[str, int] | None:
    if not isinstance(value, dict) or any(type(value.get(name)) is not int for name in names):
        return None
    return {name: value[name] for name in names}


def _apply_result(stored: dict[str, Any], *, include_addresses: bool) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if totals := _counts(stored.get("totals"), ("add", "change", "destroy")):
        result["totals"] = totals
    if completed := _counts(stored.get("completed"), ("create", "update", "delete")):
        result["completed"] = completed
    operations = stored.get("operations")
    if include_addresses and isinstance(operations, list):
        # Masked again, because a row can be older than the present rules.
        result["operations"] = [
            {"address": public_address(str(item["address"])), "action": item["action"], "status": item["status"]}
            for item in operations
        ]
        if stored.get("operations_truncated") is True:
            result["operations_truncated"] = True
    return result


def mutation_folder(row: dict[str, Any], *, include_addresses: bool) -> dict[str, Any]:
    """Return the public fields of one folder. An absent ``apply_result`` means unknown, never zero."""
    view = {name: row[name] for name in _FOLDER_FIELDS if row.get(name) is not None}
    outcome = row.get("outcome")
    if isinstance(outcome, dict) and outcome.get("error"):
        view["outcome"] = {"error": outcome["error"]}
    if isinstance(row.get("apply_result"), dict):
        view["apply_result"] = _apply_result(row["apply_result"], include_addresses=include_addresses)
    return view
