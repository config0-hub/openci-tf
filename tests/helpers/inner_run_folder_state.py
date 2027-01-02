# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Behavioral helpers mirroring rendered inner run-folder ASL data transformations."""
from __future__ import annotations

from typing import Any


def collect_task_parameters(state: dict[str, Any], *, mutation: bool) -> dict[str, Any]:
    """Mirror lane-specialized Collect task parameters after ProbeDone."""
    result = state["probe"]
    params = {
        "exec_id": result["exec_id"],
        "attempt": result["attempt"],
        "succeeded": result["succeeded"],
        "credential_expired": result["credential_expired"],
        "steps": result["steps"],
        "error": result["error"],
        "pointers": result["pointers"],
        "action": state["action"],
        "repo_name": state["repo_name"],
        "commit_hash": state["commit_hash"],
        "rules_commit": state["rules_commit"],
        "rules_tree": state["rules_tree"],
        "account_id": state["account_id"],
        "folder": state["folder"],
        "run_id": state["run_id"],
        "submitted_at": result["submitted_at"],
    }
    if mutation:
        params["source_plan_run_id"] = state["source_plan_run_id"]
    params["step_index"] = state.get("step_index", 0)
    params["pipeline_plan_focus"] = state.get("pipeline_plan_focus") is True
    build_id = result.get("codebuild_build_id")
    if isinstance(build_id, str) and build_id:
        params["codebuild_build_id"] = build_id
    step_failure = result.get("step_failure")
    if isinstance(step_failure, dict):
        params["step_failure"] = step_failure
    return params


def resolve_task_parameters(parameters: dict[str, object], state: dict[str, object]) -> dict[str, object]:
    """Resolve Step Functions Task Parameters; missing JSONPath raises KeyError."""
    resolved: dict[str, object] = {}
    for key, value in parameters.items():
        if key.endswith(".$") and isinstance(value, str) and value.startswith("$."):
            plain = key[:-2]
            cur: object = state
            for part in value[2:].split("."):
                if not isinstance(cur, dict) or part not in cur:
                    raise KeyError(f"JSONPath {value} not found")
                cur = cur[part]
            resolved[plain] = cur
        else:
            resolved[key] = value
    return resolved


def route_after_placeholder_failure(action: str) -> str:
    """Mirror RenderPlaceholder catch routing for mutation concurrency."""
    if action in {"apply", "destroy"}:
        return "RunFoldersSequential"
    return "NextStep"
