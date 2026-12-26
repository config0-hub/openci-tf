# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Confirm apply/destroy intent tokens and start execution runs."""
from __future__ import annotations

from collections.abc import Callable
from subprocess import TimeoutExpired
from typing import Any

from src.domain.intent.gates import evaluate_confirm_gates
from src.domain.intent.models import IntentGateFailure
from src.domain.intent.plan_lookup import find_newest_fresh_plan_run, load_checked_plans, pinned_plan_has_rules
from src.platform.git.clone import resolve_rules
from src.platform.github.client import GitHubClient
from src.platform.aws.intent_registry import IntentTokenConflictError, IntentTokenNotReadyError
from src.services.intent.registry import get_intent, mark_intent_used


def confirm_intent(
    *,
    token: str,
    action: str,
    commit_hash: str,
    trigger_id: str,
    pr_number: int,
    repo_name: str,
    settings: dict[str, Any],
    github: Callable[[str], tuple[str, GitHubClient]],
) -> tuple[list[IntentGateFailure], dict[str, Any] | None]:
    """Check an intent again and mark it used. ``github`` maps a token path to the token and its client."""
    record = get_intent(token)
    if record is None:
        return [IntentGateFailure("unknown confirmation token")], None
    if record.action != action:
        return [IntentGateFailure(f"token is for tf {record.action}, not tf {action}")], None
    if (
        record.requested_comment_id is None
        or record.requested_comment_body is None
        or record.intent_comment_id is None
    ):
        return [IntentGateFailure("intent not ready; comment metadata is still publishing")], None
    failures = evaluate_confirm_gates(
        record=record,
        commit_hash=commit_hash,
        trigger_id=trigger_id,
        pr_number=pr_number,
        repo_name=repo_name,
    )
    if failures:
        return failures, None
    if not record.folder_pins or tuple(pin.folder for pin in record.folder_pins) != record.folders:
        return [IntentGateFailure("Missing pinned plans. Run a fresh plan.")], None
    github_token, _client = github(settings["ssm_openci_tf_github_token"])
    try:
        _, tree = resolve_rules(settings["git_url"], repo_name=repo_name, token=github_token)
        checked_plans = load_checked_plans(
            trigger_id=trigger_id, repo_name=repo_name, pr_number=pr_number, rules_tree=tree,
        )
    except (ValueError, RuntimeError, TimeoutExpired):
        return [IntentGateFailure("Could not verify the current repository rules or plan history. Run a fresh plan.")], None
    for pin in record.folder_pins:
        if checked_plans is None:
            if pinned_plan_has_rules(
                repo_name=repo_name, pr_number=pr_number, run_id=pin.source_run_id,
                folder=pin.folder, mutation_action=action,
            ):
                return [IntentGateFailure("Pinned plan is no longer valid. Run a fresh plan.", folder=pin.folder)], None
            continue
        lookup = find_newest_fresh_plan_run(
            trigger_id=trigger_id, repo_name=repo_name, pr_number=pr_number, folder=pin.folder,
            mutation_action=action, commit_hash=commit_hash, account_id=pin.account_id,
            expected_tf_runtime=pin.tf_runtime, checked_plans=checked_plans,
        )
        match = lookup.match
        if (not match or match["run_id"] != pin.source_run_id or match["plan_sha256"] != pin.plan_sha256
                or match["plan_artifact_name"] != pin.plan_artifact_name):
            return [IntentGateFailure("Pinned plan is no longer valid. Run a fresh plan.", folder=pin.folder)], None
    try:
        confirmed = mark_intent_used(token, trigger_id=trigger_id, pr_number=pr_number)
    except (IntentTokenConflictError, IntentTokenNotReadyError) as error:
        return [IntentGateFailure(str(error))], None
    folder_pins = {
        pin.folder: {
            "source_run_id": pin.source_run_id,
            "plan_sha256": pin.plan_sha256,
            "plan_artifact_name": pin.plan_artifact_name,
            "account_id": pin.account_id,
            "tf_runtime": pin.tf_runtime,
            "account_binding": pin.account_binding,
        }
        for pin in confirmed.folder_pins
    }
    return [], {
        "action": confirmed.action,
        "folders": list(confirmed.folders),
        "commit_hash": confirmed.commit_hash,
        "source_plan_run_id": confirmed.source_run_id,
        "folder_pins": folder_pins,
        "intent_token": confirmed.token,
        "pipeline": confirmed.pipeline,
        "step_index": confirmed.step_index,
        "step_count": confirmed.step_count,
        "pipeline_sha256": confirmed.pipeline_sha256,
        "requested_comment_id": confirmed.requested_comment_id,
        "requested_comment_body": confirmed.requested_comment_body,
        "intent_comment_id": confirmed.intent_comment_id,
    }
