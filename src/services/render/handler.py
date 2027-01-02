# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render bounded execution outcomes into deterministic PR comments."""

from __future__ import annotations

import os
import time
from typing import Any, cast

import boto3  # type: ignore[import-not-found]
import requests
from botocore.exceptions import BotoCoreError, ClientError

from src.core.logging import get_logger
from src.core.models import DEFAULT_APPLY_GRACE_SECONDS, DEFAULT_DESTROY_GRACE_SECONDS
from src.core.mutation_execution_target import normalize_mutation_execution_target
from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.command.grammar import pipeline_plan_command
from src.domain.engine.artifact_limits import (
    ALLOWED_ARTIFACT_CONTENT_TYPES,
    MAX_ARTIFACT_BYTES,
)
from src.domain.engine.execution_id import compose_execution_id
from src.domain.formatters.artifacts import (
    PENDING_MARK,
    _MAX_COMMENT_CHARS,
    PRINTED_ARTIFACTS,
    checkpoint_plan,
    command_commit,
    folder_comment,
    folders_started,
    mutation_confirmed_comment,
    mutation_result_comment,
    mutation_state,
    mutation_terminal_comment,
    pending_plan_comment,
    pending_summary,
    busy_folder_comment,
    pipeline_failure_comment,
    pipeline_plan_preview_comment,
    pipeline_mutation_aggregate_comment,
    plan_destroy_count,
    run_details,
    shown_stopped_folders,
    split_run_details,
    stopped_folder_links,
    stored_checkpoint_row,
    summary,
    _human_plan_text,
    _pipeline_mutation_result_label,
)
from src.domain.formatters.console_urls import step_functions_execution_url
from src.domain.formatters.unmerged_apply import (
    UnmergedApply,
    UnmergedApplyFinding,
    unmerged_apply_warning,
)
from src.domain.intent.models import intent_record_matches_current_request
from src.domain.locks import run_lock
from src.domain.run.outcome import is_config_failure, normalize_map_outcome as _outcome
from src.domain.engine.summary import (
    build_outer_map_outcome,
    validate_outer_map_outcome,
)
from src.platform.aws.intent_registry import get_intent_record
from src.domain.engine.artifact_paths import pr_pointer_key
from src.platform.aws.s3 import UNVERIFIED_TEXT, list_text_prefix
from src.platform.aws.ssm import get_commit_status_token, get_github_token
from src.services.commit_status import CommitStatusPublisher
from src.platform.github.client import GitHubClient, comment_url, delivery_github_error_mapping
from src.platform.github.command_comment_cleanup import (
    delete_acknowledged_command_comment,
    delete_acknowledged_command_comments,
    delete_stale_confirm_token_comments,
)
from src.domain.github.comment_object_id import (
    body_has_trailing_managed_marker,
    body_is_confirm_intent_comment,
    find_mutation_run_marker,
    find_read_run_marker,
    format_mutation_run_marker,
    format_read_run_marker,
    hidden_line,
    should_emit_comment_object_marker,
)
from src.platform.github.client import find_bot_comments
from src.services.render.artifact_access import (
    _artifact_list_prefix,
    _fetch_source_plan_text,
    _plan_artifact_metadata,
    _publish_report_all_pointer,
    _scoped_pr_context,
    _unexpired_checksums,
    _verified_manifest,
)
from src.services.render.comments import (
    _delete_and_repost,
    _delete_and_repost_unmanaged,
    _delete_generated_comment,
    _delete_managed_comment,
    _delete_pending_comments,
    _delete_shared_aggregate,
    _delete_skip_notices,
    _delete_transient_status_comment,
    _legacy_suffix_for_managed_comment,
    _managed_comment_marker as _comments_managed_comment_marker,
    _folders_answered_since,
    _retire_answered_skip_notices,
    _skip_answer_started_comment_id,
    _run_list_key,
    _skip_notice_key,
    attach_unmerged_warning_in_details,
    strip_shared_skip_list_busy_advice,
    _with_command_context,
    SKIPPED_LIST,
)
from src.services.render.publication import (
    GitHubDelivery,
    bounded_event_snapshot,
    complete_publication_delivery,
    deferred_render_handler_output,
    load_delivered_publication_bundle,
    load_pending_for_delivery,
    publication_already_delivered,
    publication_checkpoint_credit_recorded,
    publication_ref_url,
    pull_request_url,
    record_publication_checkpoint_credit,
    replay_delivery_steps,
    save_publication_bundle,
)
from src.services.render.registry_update import (
    _grant_pipeline_checkpoint_registry,
    grant_pipeline_checkpoint_from_publication_bundle,
    _load_folder_evidence,
    _load_folder_rows,
    _persist_terminal_job_result,
    _pipeline_progress,
    _recorded_stop_reason,
    _resolve_run_id,
    _run_drift_detected as _registry_run_drift_detected,
    _terminalize_run_registry,
    _terminal_status,
    _update_run_registry,
)
from src.services.mutation_comment import MutationComment
from src.services.unmerged_apply import UnmergedApplyLookup

MUTATION_ACTIONS = frozenset({"apply", "destroy"})
MANAGED_COMMENT_ACTIONS = frozenset({"plan", "plan_destroy", "drift", "report", "apply", "destroy"})
# The hidden line that names the run, and the warning that a later stop adds.
_RUN_MARKER_RESERVE = 600
_TERMINAL_CLEANUP_ATTEMPTS = 3
_TERMINAL_CLEANUP_RETRY_SECONDS = 0.25

logger = get_logger(__name__)

# Re-exported for existing unit tests that pin the render/registry seam.
_managed_comment_marker = _comments_managed_comment_marker
_run_drift_detected = _registry_run_drift_detected


def _mutation_comment(client: GitHubClient, event: dict[str, Any]) -> MutationComment:
    """Return the one comment of this apply or destroy run. It starts as the confirmation prompt."""
    webhook = event["webhook_info"]
    prompt_id = event.get("intent_comment_id")
    return MutationComment(
        client, webhook["repo_name"], webhook["pr_number"], _resolve_run_id(event),
        prompt_id if type(prompt_id) is int else None,
    )


def _summary_uses_report_all(action: str) -> bool:
    return action == "report"


def _folder_comment_key(action: str, folder: str, *, config_failed: bool = False) -> str:
    """Keep real folders named ``all`` or ``config`` apart from the comments that use those names.

    The summary owns ``all``, except for a report, which has its own comment type. A configuration
    that did not resolve is reported as ``config``. No discovered folder starts with ``./``.
    """
    if config_failed:
        return "./config"
    if folder == "all" and not _summary_uses_report_all(action):
        return "./all"
    return folder


def _aws_region() -> str:
    return (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )


def _console_url(execution_arn: str | None) -> str | None:
    if not isinstance(execution_arn, str) or not execution_arn:
        return None
    return step_functions_execution_url(execution_arn, region=_aws_region())


def _should_list_execution_artifacts(outcome: dict[str, Any]) -> bool:
    status = str(outcome.get("status") or "")
    if status in {"infrastructure_error", "in_progress", "skipped"}:
        return False
    execution_id = outcome.get("execution_id") or outcome.get("exec_id")
    return isinstance(execution_id, str) and bool(execution_id)


def _mutation_grace_seconds(item: dict[str, Any], action: str) -> int:
    raw = item.get("grace_seconds")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    if action == "apply":
        return DEFAULT_APPLY_GRACE_SECONDS
    if action == "destroy":
        return DEFAULT_DESTROY_GRACE_SECONDS
    raise ValueError(f"missing grace_seconds for mutation action {action}")


def _recorded_execution_target(*sources: dict[str, Any] | None) -> str | None:
    for source in sources:
        if not source:
            continue
        raw = source.get("execution_target")
        if raw == "lambda":
            return "lambda"
        if raw == "codebuild":
            return "codebuild"
    anchor_ids = {
        source.get("execution_id")
        for source in sources
        if source and isinstance(source.get("execution_id"), str) and source.get("execution_id")
    }
    if len(anchor_ids) == 0:
        from src.core.aws_ids import is_valid_codebuild_build_id

        for source in sources:
            if not source:
                continue
            build_id = source.get("codebuild_build_id")
            if isinstance(build_id, str) and is_valid_codebuild_build_id(build_id):
                return "codebuild"
        return None
    if len(anchor_ids) != 1:
        return None
    anchor = next(iter(anchor_ids))
    for source in sources:
        if not source or source.get("execution_id") != anchor:
            continue
        build_id = source.get("codebuild_build_id")
        if isinstance(build_id, str) and build_id.strip():
            return "codebuild"
    return None


def _mutation_outcome_execution_target(run_id: str, outcome: dict[str, Any]) -> str | None:
    recorded = _recorded_execution_target(outcome)
    if recorded is not None:
        return recorded
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return None
    folder = outcome.get("folder")
    if not isinstance(folder, str) or not folder:
        return None
    attempt_value = outcome.get("attempt", 0)
    attempt = int(attempt_value) if type(attempt_value) is int else 0
    from src.platform.aws.run_registry import RunRegistryError, get_folder_submission

    try:
        submission = get_folder_submission(run_id, folder, attempt)
    except (BotoCoreError, ClientError, RunRegistryError) as error:
        logger.warning(
            "folder submission not read for execution target: %s",
            type(error).__name__,
            extra={"run_id": run_id, "folder": folder},
        )
        return None
    if submission and submission.get("execution_id") == outcome.get("execution_id"):
        return _recorded_execution_target(submission, outcome)
    return None


def _mutation_codebuild_url(outcome: dict[str, Any], *, execution_target: str | None = None) -> str | None:
    target = _recorded_execution_target(
        {"execution_target": execution_target} if execution_target is not None else None,
        outcome,
    )
    if target != "codebuild":
        return None
    build_id = outcome.get("codebuild_build_id")
    project = os.environ.get("ENGINE_CODEBUILD_PROJECT_NAME", "")
    if not project:
        return None
    from src.core.aws_ids import is_valid_codebuild_build_id
    from src.domain.formatters.console_urls import codebuild_build_url

    if not isinstance(build_id, str) or not is_valid_codebuild_build_id(build_id):
        exec_id = outcome.get("execution_id") or outcome.get("exec_id")
        if not isinstance(exec_id, str):
            return None
        from src.platform.aws import engine

        build_id = engine.resolve_codebuild_build_id(
            project, exec_id, max_attempts=1, sleep_seconds=0
        )
    if not isinstance(build_id, str) or not is_valid_codebuild_build_id(build_id):
        return None
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    return codebuild_build_url(
        project,
        build_id,
        region=region,
        account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        identity_center_start_url=os.environ.get("AWS_CONSOLE_START_URL") or None,
        identity_center_role_name=os.environ.get("AWS_CONSOLE_ROLE_NAME") or None,
    )


def _source_plan_run_id(outcome: dict[str, Any], manifest: dict[str, Any] | None) -> str | None:
    """Return the run of the applied plan, from the recorded outcome or the verified manifest."""
    source = outcome.get("source_plan_run_id") or (manifest or {}).get("source_plan_run_id")
    return source if isinstance(source, str) and source else None


def _pipeline_mutation_footer(
    event: dict[str, Any],
    action: str,
    outcomes: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
) -> str | None:
    if action not in {"apply", "destroy"}:
        return None
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return None
    pipeline = webhook.get("pipeline")
    step_index = webhook.get("pipeline_step_index")
    step_count = webhook.get("pipeline_step_count")
    if not isinstance(pipeline, str) or not pipeline:
        return None
    if not isinstance(step_index, int) or isinstance(step_index, bool):
        return None
    if not isinstance(step_count, int) or isinstance(step_count, bool):
        return None
    if step_index < 1 or step_count < 1 or step_index > step_count:
        raise ValueError("invalid pipeline mutation step metadata")
    if _terminal_status(outcomes, skipped) != "succeeded":
        return None
    if step_index < step_count:
        return (
            "> [!NOTE]\n"
            f"> Pipeline `{pipeline}` recorded step {step_index} of {step_count}."
        )
    verb = "applied" if action == "apply" else "destroyed"
    return f"> [!NOTE]\n> Every step of pipeline `{pipeline}` has a confirmed success ({step_count} folders {verb})."


def _is_pipeline_mutation(event: dict[str, Any], action: str) -> bool:
    if action not in {"apply", "destroy"}:
        return False
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return False
    pipeline = webhook.get("pipeline")
    return isinstance(pipeline, str) and bool(pipeline)


def _pipeline_aggregate_identity(event: dict[str, Any], action: str) -> dict[str, Any] | None:
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return None
    pipeline = webhook.get("pipeline")
    pipeline_sha256 = webhook.get("pipeline_sha256")
    trigger_id = webhook.get("trigger_id")
    repo_name = webhook.get("repo_name")
    pr_number = webhook.get("pr_number")
    commit_hash = webhook.get("commit_hash")
    if action not in {"apply", "destroy"}:
        return None
    if (
        not isinstance(pipeline, str)
        or not isinstance(pipeline_sha256, str)
        or not isinstance(trigger_id, str)
        or not isinstance(repo_name, str)
        or type(pr_number) is not int
        or not isinstance(commit_hash, str)
    ):
        return None
    return {
        "trigger_id": trigger_id,
        "repo_name": repo_name,
        "pipeline": pipeline,
        "action": action,
        "pr_number": pr_number,
        "commit_hash": commit_hash.lower(),
        "pipeline_sha256": pipeline_sha256,
    }


def _checkpoint_row_from_outcome(
    *,
    step_index: int,
    step_count: int,
    action: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
) -> dict[str, Any]:
    folder = str(outcome.get("folder") or "")
    plan_show = artifacts.get("plan-show.out", "")
    pinned = "plan.tfplan" if action == "apply" else "destroy.plan.tfplan"
    succeeded = outcome.get("succeeded") is True and str(outcome.get("status") or "") not in {
        "failed",
        "infrastructure_error",
        "in_progress",
        "skipped",
    }
    result = outcome.get("apply_result")
    totals = {"apply_result": {"totals": result["totals"]}} if isinstance(result, dict) and result.get("totals") else {}
    return {
        "checkpoint_index": step_index,
        "folder": folder,
        "account_id": str(outcome.get("account_id") or ""),
        **checkpoint_plan(plan_show),
        "pinned_plan_artifact": pinned,
        "replanned_after_prior": step_index > 1,
        "confirmation_status": "Confirmed ✅",
        "result_label": _pipeline_mutation_result_label(action, succeeded=succeeded),
        "succeeded": succeeded,
        **totals,
    }


def _merge_checkpoint_rows(
    prior_rows: list[dict[str, Any]],
    current_row: dict[str, Any],
) -> list[dict[str, Any]]:
    merged = [row for row in prior_rows if row.get("checkpoint_index") != current_row["checkpoint_index"]]
    merged.append(current_row)
    merged.sort(key=lambda row: int(row.get("checkpoint_index") or 0))
    return merged


# Must match platform.aws.run_registry.pipeline_aggregate._MAX_CHECKPOINT_ROWS.
_PIPELINE_AGGREGATE_MAX_CHECKPOINT_ROWS = 50


def _checkpoint_rows_truncated(prior_rows: list[dict[str, Any]]) -> bool:
    return (
        len(prior_rows) >= _PIPELINE_AGGREGATE_MAX_CHECKPOINT_ROWS
        and prior_rows
        and min(int(row.get("checkpoint_index") or 0) for row in prior_rows) > 1
    )


def _pipeline_aggregate_cumulative_counts(
    prior_rows: list[dict[str, Any]],
    current_row: dict[str, Any],
    *,
    cumulative_succeeded: int | None,
    cumulative_failed: int | None,
) -> tuple[int | None, int | None]:
    """Return persisted cumulative counts only when checkpoint rows were truncated."""
    if not _checkpoint_rows_truncated(prior_rows):
        return None, None
    succeeded = cumulative_succeeded or 0
    failed = cumulative_failed or 0
    current_index = int(current_row.get("checkpoint_index") or 0)
    prior_by_index = {
        int(row.get("checkpoint_index") or 0): row for row in prior_rows
    }
    prior_row = prior_by_index.get(current_index)
    if prior_row is None:
        if current_row.get("succeeded") is True:
            succeeded += 1
        elif current_row.get("succeeded") is False:
            failed += 1
    else:
        prior_succeeded = prior_row.get("succeeded")
        current_succeeded = current_row.get("succeeded")
        if prior_succeeded is not True and current_succeeded is True:
            succeeded += 1
        elif prior_succeeded is not False and current_succeeded is False:
            failed += 1
        elif prior_succeeded is True and current_succeeded is not True:
            succeeded -= 1
        elif prior_succeeded is False and current_succeeded is not True:
            failed -= 1
    return succeeded, failed


def _managed_comment_run_owner(body: str) -> str | None:
    read_marker = find_read_run_marker(body)
    if read_marker:
        return read_marker["run_id"]
    mutation_marker = find_mutation_run_marker(body)
    return mutation_marker["run_id"] if mutation_marker else None


def _publication_run_id_order(run_id: str) -> tuple[int, str]:
    head, _, tail = run_id.partition(".")
    return (int(head) if head.isdigit() else 0, tail)


def _delivery_superseded_managed_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    delivery_run_id: str,
    delivery_commit_hash: str,
    report_all: bool = False,
) -> int | None:
    """Return the live comment id when another run already owns this identity on the same commit."""
    commit = delivery_commit_hash.lower()
    marker = _comments_managed_comment_marker(
        repo,
        pr,
        action,
        folder,
        report_all=report_all,
    )

    def matches_managed(comment_body: str) -> bool:
        return body_has_trailing_managed_marker(comment_body, marker)

    for comment in find_bot_comments(client, repo, pr, (marker, matches_managed)):
        run = find_read_run_marker(comment["body"])
        if run is None:
            continue
        if str(run.get("commit") or "").lower() != commit:
            continue
        owner = run["run_id"]
        if owner == delivery_run_id:
            return None
        if _publication_run_id_order(owner) > _publication_run_id_order(delivery_run_id):
            return int(comment["id"])
    return None


def _delivery_answered_skip_folders(
    client: GitHubClient,
    bundle: dict[str, Any],
    repo: str,
    pr: int,
    action: str,
) -> list[str]:
    """Folders whose skip notices may retire after deferred GitHub delivery."""
    outcomes = bundle.get("outcomes")
    if not isinstance(outcomes, list):
        outcomes = []
    skipped_items = list(bundle.get("skipped") or [])
    answered = [
        str(item["folder"])
        for item in outcomes
        if isinstance(item, dict)
        and not is_config_failure(item)
        and item.get("status") != "in_progress"
    ]
    snapshot = bundle.get("event_snapshot")
    if not isinstance(snapshot, dict):
        return sorted({folder for folder in answered if folder})
    webhook = snapshot.get("webhook_info")
    if not isinstance(webhook, dict):
        return sorted({folder for folder in answered if folder})
    commit_hash = webhook.get("commit_hash")
    if not isinstance(commit_hash, str) or len(commit_hash) != 40:
        return sorted({folder for folder in answered if folder})
    run_id = str(bundle.get("delivery_run_id") or snapshot.get("run_id") or "")
    busy_folders = [
        str(item["folder"])
        for item in skipped_items
        if isinstance(item, dict) and item.get("folder")
    ]
    if not busy_folders:
        return sorted({folder for folder in answered if folder})
    holders = {
        str(item["folder"]): str(item["holder_run_id"])
        for item in skipped_items
        if isinstance(item, dict) and item.get("holder_run_id")
    }
    command_comment_id = webhook.get("comment_id")
    cid = command_comment_id if isinstance(command_comment_id, int) else None
    skip_answer_started_id = bundle.get("skip_answer_started_id")
    started_override = skip_answer_started_id if isinstance(skip_answer_started_id, int) else None
    answered += _folders_answered_since(
        client,
        repo,
        pr,
        action,
        {folder: _folder_comment_key(action, folder) for folder in busy_folders},
        commit_hash,
        run_id=run_id,
        command_comment_id=cid,
        holders=holders,
        skip_answer_started_id=started_override,
    )
    return sorted({folder for folder in answered if folder})


def _skip_retire_context_from_bundle(
    bundle: dict[str, Any],
) -> tuple[str, int | None, dict[str, str], int | None]:
    snapshot = bundle.get("event_snapshot")
    if not isinstance(snapshot, dict):
        return "", None, {}, None
    webhook = snapshot.get("webhook_info")
    if not isinstance(webhook, dict):
        return "", None, {}, None
    run_id = str(bundle.get("delivery_run_id") or snapshot.get("run_id") or "")
    command_comment_id = webhook.get("comment_id")
    cid = command_comment_id if isinstance(command_comment_id, int) else None
    holders = {
        str(item["folder"]): str(item["holder_run_id"])
        for item in list(bundle.get("skipped") or [])
        if isinstance(item, dict) and item.get("holder_run_id")
    }
    skip_answer_started_id = bundle.get("skip_answer_started_id")
    started = skip_answer_started_id if isinstance(skip_answer_started_id, int) else None
    return run_id, cid, holders, started


def _retire_answered_skip_notices_for_delivery(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    _folders: list[str],
    commit_hash: str,
    *,
    bundle: dict[str, Any],
) -> None:
    answered = _delivery_answered_skip_folders(client, bundle, repo, pr, action)
    if not answered:
        return
    skip_run_id, command_comment_id, holders, skip_answer_started_id = _skip_retire_context_from_bundle(bundle)
    _retire_answered_skip_notices(
        client,
        repo,
        pr,
        action,
        answered,
        commit_hash,
        skip_run_id=skip_run_id,
        command_comment_id=command_comment_id,
        holders=holders,
        skip_answer_started_id=skip_answer_started_id,
    )


def _delete_generated_comment_for_delivery(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    delivery_run_id: str,
    delivery_commit_hash: str,
    report_all: bool = False,
) -> None:
    if _delivery_superseded_managed_comment(
        client,
        repo,
        pr,
        action,
        folder,
        delivery_run_id=delivery_run_id,
        delivery_commit_hash=delivery_commit_hash,
        report_all=report_all,
    ) is not None:
        return
    _delete_generated_comment(
        client, repo, pr, action, folder, report_all=report_all
    )


def _delete_pipeline_plan_preview_placeholder_for_delivery(
    client: GitHubClient,
    repo: str,
    pr: int,
    mutation_action: str,
    *,
    delivery_run_id: str,
    delivery_commit_hash: str,
) -> None:
    preview_action = "plan_destroy" if mutation_action == "destroy" else "plan"
    report_all = _summary_uses_report_all(preview_action)
    if (
        _delivery_superseded_managed_comment(
            client,
            repo,
            pr,
            preview_action,
            "all",
            delivery_run_id=delivery_run_id,
            delivery_commit_hash=delivery_commit_hash,
            report_all=report_all,
        )
        is not None
    ):
        return
    _delete_pipeline_plan_preview_placeholder(client, repo, pr, mutation_action)


def _delete_and_repost_for_delivery(
    client: GitHubClient,
    repo: str,
    pr: int,
    body: str,
    action: str,
    folder: str,
    *,
    delivery_run_id: str | None = None,
    delivery_commit_hash: str = "",
    **kwargs: Any,
) -> int:
    """Replace a managed comment unless another run already owns that identity on the same commit."""
    if delivery_run_id:
        existing = _delivery_superseded_managed_comment(
            client,
            repo,
            pr,
            action,
            folder,
            delivery_run_id=delivery_run_id,
            delivery_commit_hash=delivery_commit_hash,
            report_all=bool(kwargs.get("report_all")),
        )
        if existing is not None:
            return existing
    return _delete_and_repost(client, repo, pr, body, action, folder, **kwargs)


def _delete_pipeline_plan_preview_placeholder(
    client: GitHubClient,
    repo: str,
    pr: int,
    mutation_action: str,
) -> None:
    preview_action = "plan_destroy" if mutation_action == "destroy" else "plan"
    report_all = _summary_uses_report_all(preview_action)
    _delete_managed_comment(
        client,
        repo,
        pr,
        _comments_managed_comment_marker(
            repo, pr, preview_action, "all", report_all=report_all
        ),
        legacy_suffix=_legacy_suffix_for_managed_comment(
            preview_action, "all", report_all=report_all
        ),
        preview=preview_action == "plan_destroy",
    )


def _pipeline_mutation_aggregate_body(
    event: dict[str, Any],
    *,
    action: str,
    outcomes: list[dict[str, Any]],
    artifacts_by_folder: dict[str, dict[str, str]],
    footer: str | None,
    source_plan_run_id: str | None = None,
) -> tuple[str, list[dict[str, Any]], int | None]:
    webhook = event["webhook_info"]
    pipeline = str(webhook.get("pipeline") or "")
    step_index = webhook.get("pipeline_step_index")
    step_count = webhook.get("pipeline_step_count")
    if not isinstance(step_index, int) or not isinstance(step_count, int):
        raise ValueError("pipeline mutation render requires step metadata")
    if not outcomes:
        raise ValueError("pipeline mutation render requires one folder outcome")
    outcome = outcomes[0]
    folder = str(outcome.get("folder") or "")
    artifacts = artifacts_by_folder.get(folder, {})
    current_row = _checkpoint_row_from_outcome(
        step_index=step_index,
        step_count=step_count,
        action=action,
        outcome=outcome,
        artifacts=artifacts,
    )
    prior_rows: list[dict[str, Any]] = []
    prior_comment_id: int | None = None
    cumulative_succeeded: int | None = None
    cumulative_failed: int | None = None
    identity = _pipeline_aggregate_identity(event, action)
    if identity is not None and os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        from src.platform.aws.run_registry.pipeline_aggregate import (
            get_pipeline_aggregate_state,
        )

        state = get_pipeline_aggregate_state(**identity)
        if isinstance(state, dict):
            if isinstance(state.get("checkpoint_rows"), list):
                prior_rows = [
                    stored_checkpoint_row(row) for row in state["checkpoint_rows"] if isinstance(row, dict)
                ]
            if type(state.get("comment_id")) is int:
                prior_comment_id = state["comment_id"]
            if type(state.get("cumulative_succeeded")) is int:
                cumulative_succeeded = state["cumulative_succeeded"]
            if type(state.get("cumulative_failed")) is int:
                cumulative_failed = state["cumulative_failed"]
    checkpoint_rows = _merge_checkpoint_rows(prior_rows, current_row)
    cumulative_succeeded, cumulative_failed = _pipeline_aggregate_cumulative_counts(
        prior_rows,
        current_row,
        cumulative_succeeded=cumulative_succeeded,
        cumulative_failed=cumulative_failed,
    )
    header = _with_command_context(event, "", include_metadata=False)
    marker = format_mutation_run_marker(_resolve_run_id(event), finished=True)
    body = pipeline_mutation_aggregate_comment(
        action=action,
        pipeline=pipeline,
        checkpoint_count=step_count,
        checkpoint_rows=checkpoint_rows,
        footer=footer,
        reserved_text=f"{header}\n\n{marker}",
        metadata_lines=[
            f"- Run ID: `{event.get('run_id')}`",
            f"- Source plan run ID: `{source_plan_run_id or 'unknown'}`",
        ],
        cumulative_succeeded=cumulative_succeeded,
        cumulative_failed=cumulative_failed,
        current_step=step_index,
    )
    visible, details = split_run_details(body)
    return "\n\n".join([visible, header, run_details(details)]), checkpoint_rows, prior_comment_id


def _mutation_result_body(
    event: dict[str, Any],
    results: list[tuple[dict[str, Any], str]],
    source_plan_run_ids: dict[str, str | None],
) -> str:
    """Build the one result of an apply or destroy. Several folders share it."""
    run_id = _resolve_run_id(event)
    if len(results) == 1:
        [(outcome, body)] = results
        account_id = outcome.get("account_id")
        return _with_command_context(
            event, body, run_id=run_id, comments_removed=True,
            account_id=account_id if isinstance(account_id, str) else None,
            source_plan_run_id=source_plan_run_ids.get(outcome["folder"]),
        )

    def with_context(text: str) -> str:
        return _with_command_context(event, text, run_id=run_id, comments_removed=True, include_account=False)

    overview = summary([outcome for outcome, _ in results], action=str(event["action"]))
    room = _MAX_COMMENT_CHARS - len(with_context("")) - _RUN_MARKER_RESERVE
    return with_context(mutation_result_comment(overview, results, max_chars=room))


def _mutation_folder_comment(
    folder: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    *,
    action: str,
    commit_hash: str,
    console_url: str | None,
    run_id: str,
    repo_name: str,
    pr_number: int | None,
    existing_names: frozenset[str] | None = None,
    source_plan_run_id: str | None = None,
    manifest: dict[str, Any] | None = None,
) -> str:
    state = mutation_state(outcome)
    succeeded = state == "succeeded"
    plan_artifact = "plan.tfplan" if action == "apply" else "destroy.plan.tfplan"
    plan_show = artifacts.get("plan-show.out", "")
    plan_pointer = None
    # Only the verified manifest says which plan this run applied.
    if not plan_show.strip() and succeeded and manifest and manifest.get("source_plan_run_id"):
        source = _fetch_source_plan_text(
            repo_name=repo_name,
            folder=folder,
            action=action,
            source_run_id=manifest["source_plan_run_id"],
            pr_number=pr_number,
            commit_hash=commit_hash,
        )
        if source is not None:
            plan_pointer, plan_show = source
    execution_target = _mutation_outcome_execution_target(run_id, outcome)
    codebuild_url = _mutation_codebuild_url(outcome, execution_target=execution_target)
    terminal_error = None
    if not succeeded:
        terminal_error = redact_and_bound_terminal_evidence(
            outcome.get("error") or "unknown error"
        )
        if not isinstance(terminal_error, str):
            raise TypeError("mutation terminal error must be a string")
    return mutation_terminal_comment(
        action=action,
        folder=folder,
        account_id=str(outcome.get("account_id") or ""),
        commit_hash=commit_hash,
        succeeded=succeeded,
        pinned_plan_artifact=plan_artifact,
        console_url=console_url,
        codebuild_url=codebuild_url,
        codebuild_account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        plan_show_text=plan_show or None,
        plan_show_pointer=plan_pointer,
        source_plan_run_id=source_plan_run_id,
        error=terminal_error,
        run_id=run_id,
        repo_name=repo_name,
        pr_number=pr_number,
        existing_names=existing_names,
        tmp_bucket=os.environ.get("TMP_BUCKET_NAME", ""),
        region=_aws_region(),
        hub_account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        identity_center_start_url=os.environ.get("AWS_CONSOLE_START_URL") or None,
        identity_center_role_name=os.environ.get("AWS_CONSOLE_ROLE_NAME") or None,
        state=state,
        apply_result=outcome.get("apply_result"),
        failure_details=outcome.get("failure_details"),
        config_failed=is_config_failure({**outcome, "folder": folder}),
        execution_target=execution_target,
    )


def _linked_names(
    artifacts: dict[str, str], checksums: dict[str, str], *, action: str, trusted: bool, failed: bool
) -> frozenset[str]:
    """Return the files that the comment of one folder may link. ``trusted`` says that the manifest is verified."""

    def linked(name: str, text: str) -> bool:
        if name == "manifest.json":
            return trusted
        # A run that failed early lists no files, and its logs are still there to read.
        if name not in checksums and (failed or action in {"apply", "destroy"}):
            return failed
        if action in {"apply", "destroy"}:
            return not text.startswith("[artifact rejected:")
        return text != UNVERIFIED_TEXT

    return frozenset(name for name, text in artifacts.items() if linked(name, text))


def _render_folder_body(
    folder: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    *,
    action: str,
    commit_hash: str,
    console_url: str | None,
    run_id: str,
    repo: str,
    source_plan_run_id: str | None,
    pr_number: int | None = None,
    existing_names: frozenset[str] | None = None,
    approved_plan_pointer_key: str | None = None,
    manifest: dict[str, Any] | None = None,
    warning: str = "",
    pipeline: str | None = None,
    run_succeeded: bool = True,
    include_compact_summary: bool = False,
    folder_urls: dict[str, str] | None = None,
) -> str:
    if action in {"apply", "destroy"}:
        return _mutation_folder_comment(
            folder,
            outcome,
            artifacts,
            action=action,
            commit_hash=commit_hash,
            console_url=console_url,
            run_id=run_id,
            repo_name=repo,
            pr_number=pr_number,
            existing_names=existing_names,
            source_plan_run_id=source_plan_run_id,
            manifest=manifest,
        )
    body = folder_comment(
        folder,
        outcome,
        artifacts,
        action=action,
        commit_hash=commit_hash,
        console_url=console_url,
        run_id=run_id,
        repo_name=repo,
        pr_number=pr_number,
        existing_names=existing_names,
        tmp_bucket=os.environ.get("TMP_BUCKET_NAME", ""),
        region=_aws_region(),
        hub_account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        identity_center_start_url=os.environ.get("AWS_CONSOLE_START_URL") or None,
        identity_center_role_name=os.environ.get("AWS_CONSOLE_ROLE_NAME") or None,
        approved_plan_pointer_key=approved_plan_pointer_key,
        pipeline=pipeline,
        run_succeeded=run_succeeded,
        include_compact_summary=include_compact_summary,
        folder_urls=folder_urls,
    )
    return attach_unmerged_warning_in_details(body, warning) if warning else body


def _pipeline_plan_focus_enabled(event: dict[str, Any]) -> bool:
    return event.get("pipeline_plan_focus") is True


def _should_post_final_summary(
    action: str,
    render_items: list[dict[str, Any]],
    *,
    pipeline_plan_focus: bool = False,
) -> bool:
    """Post a linked multi-folder summary when more than one folder row is rendered."""
    if pipeline_plan_focus:
        return False
    return len(render_items) > 1


def _placeholder_posts_shared_pending(
    action: str,
    *,
    folder_count: int,
    skipped: bool,
    pipeline_plan_focus: bool,
) -> bool:
    """Whether the placeholder pass posts the shared pending list comment."""
    if pipeline_plan_focus:
        return True
    if skipped or folder_count > 1:
        return True
    return action != "report"


def _render_placeholder(event: dict[str, Any]) -> dict[str, Any]:
    if not _uses_github_pr(event):
        return {
            "placeholder_rendered": False,
            "placeholder_skipped": "registry-only ingress",
        }
    webhook = event["webhook_info"]
    repo, pr = webhook["repo_name"], webhook["pr_number"]
    commit_hash = webhook.get("commit_hash") or ""
    action = event.get("action", "plan")
    run_id = (
        event.get("run_id")
        if isinstance(event.get("run_id"), str) and event.get("run_id")
        else None
    )
    console_url = _console_url(event.get("execution_arn"))
    skipped = [
        item
        for item in event.get("skipped", [])
        if isinstance(item, dict) and item.get("folder")
    ]
    folders = [
        item
        for item in event.get("map_items", [])
        if isinstance(item, dict) and item.get("folder")
    ]
    if not folders and not skipped:
        return {
            "placeholder_rendered": False,
            "placeholder_skipped": "no launched folders",
        }
    token = get_github_token(event["settings"]["ssm_openci_tf_github_token"])
    client = GitHubClient(token)
    if action in MUTATION_ACTIONS:
        waits = [(item["folder"], _mutation_grace_seconds(item, action)) for item in folders]
        body = mutation_confirmed_comment(action=action, waits=waits, console_url=console_url)
        _mutation_comment(client, event).show_progress(
            _with_command_context(event, body, run_id=run_id, include_account=False)
        )
        return {"placeholder_rendered": True}
    pipeline_plan_focus = _pipeline_plan_focus_enabled(event)
    if folders:
        _delete_skip_notices(client, repo, pr, action, [item["folder"] for item in folders])
    for item in folders:
        folder = item["folder"]
        # A report comment has no run details, so its first line names the run.
        body = pending_plan_comment(
            folder, item["account_id"], commit_hash, action, run_id=run_id or "" if action == "report" else ""
        )
        if not pipeline_plan_focus:
            _delete_and_repost(
                client,
                repo,
                pr,
                _with_command_context(
                    event,
                    body,
                    run_id=run_id,
                    account_id=item.get("account_id")
                    if isinstance(item.get("account_id"), str)
                    else None,
                ),
                action,
                _folder_comment_key(action, folder),
            )
    if pipeline_plan_focus:
        preview_label = (
            "destroy order" if action == "plan_destroy" else "apply order"
        )
        pending_body = (
            f"{PENDING_MARK} Pipeline plan preview, {preview_label}: "
            f"planning {len(folders)} folder{'s' if len(folders) != 1 else ''}"
        )
        _delete_and_repost(
            client,
            repo,
            pr,
            _with_command_context(
                event,
                pending_body,
                run_id=run_id,
                include_account=False,
                include_source_plan_run_id=False,
            ),
            action,
            "all",
            report_all=_summary_uses_report_all(action),
        )
    elif _placeholder_posts_shared_pending(
        action,
        folder_count=len(folders),
        skipped=bool(skipped),
        pipeline_plan_focus=False,
    ):
        _delete_and_repost(
            client,
            repo,
            pr,
            _with_command_context(
                event,
                pending_summary(
                    folders, skipped, action=action, run_id=run_id or "" if action == "report" else ""
                ),
                run_id=run_id,
                include_account=False,
                include_source_plan_run_id=False,
            ),
            action,
            # The shared list may belong to the run that holds a skipped folder.
            _run_list_key(run_id) if skipped else "all",
            report_all=_summary_uses_report_all(action) and not skipped,
        )
    return {"placeholder_rendered": True}


def _resolved_no_op_reason(event: dict[str, Any]) -> str | None:
    if "no_op_reason" not in event or event["no_op_reason"] is None:
        return None
    reason = event["no_op_reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("no_op_reason must be a non-empty string when present")
    return reason.strip()


def _complete_deferred_github_publication(
    event: dict[str, Any],
    *,
    repo: str,
    pr: int,
    run_id: str,
    commit_hash: str,
    action: str,
    delivery: GitHubDelivery,
    outcomes: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    execution_failed: bool,
    statuses_delivered: bool,
    unmerged: dict[str, UnmergedApply] | None = None,
    deferred_lock_releases: list[tuple[Any, str, dict[str, Any], dict[str, Any]]] | None = None,
    release_all_locks: bool = False,
    terminal_override: str | None = None,
    error: str | None = None,
    blocked: bool | None = None,
    skip_answer_started_id: int | None = None,
) -> dict[str, Any]:
    """Persist terminal registry state and a delivery bundle, then release locks."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        raise ValueError("defer_github_publication requires RUN_REGISTRY_TABLE_NAME")
    from src.services.render.registry_update import (
        _persist_folder_records,
        _terminalize_run_registry,
    )

    terminal = _persist_folder_records(
        event, outcomes, action, skipped=skipped, unmerged=unmerged
    )
    if terminal_override is not None:
        terminal = terminal_override
    save_publication_bundle(
        repo_name=repo,
        run_id=run_id,
        commit_hash=commit_hash,
        bundle={
            "version": 1,
            "terminal": terminal,
            "execution_failed": execution_failed,
            "action": action,
            "steps": delivery.steps,
            "outcomes": outcomes,
            "skipped": skipped,
            "event_snapshot": bounded_event_snapshot(event),
            "report_all": action == "report" and isinstance(pr, int),
            "delivery_run_id": run_id,
            **(
                {"skip_answer_started_id": skip_answer_started_id}
                if isinstance(skip_answer_started_id, int)
                else {}
            ),
        },
        statuses_delivered=statuses_delivered,
    )
    _terminalize_run_registry(event, outcomes, action, terminal, skipped=skipped)
    if deferred_lock_releases:
        for lock_table, lock_repo, lock_event, lock_outcome in deferred_lock_releases:
            _release_folder_lock(lock_table, lock_repo, lock_event, lock_outcome)
    if release_all_locks:
        table = cast(Any, boto3.resource("dynamodb")).Table(os.environ["LOCKS_TABLE_NAME"])
        run_lock.release_all(table, run_id)
    logger.info(
        "render deferred github publication",
        extra={"run_id": run_id, "action": action, "terminal": terminal},
    )
    return deferred_render_handler_output(
        execution_failed=execution_failed,
        error=error,
        blocked=blocked,
    )


def _render_no_op(event: dict[str, Any], reason: str) -> dict[str, Any]:
    run_id = _resolve_run_id(event)
    action = event["action"]
    defer_publication = event.get("defer_github_publication") is True
    skipped: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    if _uses_github_pr(event):
        webhook = event["webhook_info"]
        repo, pr = webhook["repo_name"], webhook["pr_number"]
        commit_hash = webhook.get("commit_hash") or ""
        token = get_github_token(event["settings"]["ssm_openci_tf_github_token"])
        client = GitHubClient(token)
        delivery = GitHubDelivery(record=defer_publication)
        skip_body = _with_command_context(event, f"## Plan skipped\n\n{reason}.", run_id=run_id)
        delivery.delete_and_repost(
            _delete_and_repost,
            client,
            repo,
            pr,
            skip_body,
            "plan",
            SKIPPED_LIST,
        )
        delivery.call_void(
            "delete_transient_status_comment",
            _delete_transient_status_comment,
            client,
            repo,
            pr,
            run_id,
        )
        comment_id = webhook.get("comment_id") if isinstance(webhook.get("comment_id"), int) else None
        if comment_id is not None:
            delivery.call_void(
                "delete_acknowledged_command_comment",
                delete_acknowledged_command_comment,
                client,
                repo,
                comment_id,
            )
        if defer_publication:
            if not isinstance(commit_hash, str) or len(commit_hash) != 40:
                raise ValueError("commit_hash is required for deferred publication")
            deferred = _complete_deferred_github_publication(
                event,
                repo=repo,
                pr=pr,
                run_id=run_id,
                commit_hash=commit_hash,
                action=action,
                delivery=delivery,
                outcomes=outcomes,
                skipped=skipped,
                execution_failed=False,
                statuses_delivered=True,
                release_all_locks=True,
            )
            return {**deferred, "no_op": True, "no_op_reason": reason}
    if defer_publication:
        raise ValueError("defer_github_publication requires a pull request target")
    _update_run_registry(event, outcomes, action, skipped=skipped)
    return {
        "execution_failed": False,
        "rendered": True,
        "no_op": True,
        "no_op_reason": reason,
    }


def _uses_github_pr(event: dict[str, Any]) -> bool:
    webhook = event["webhook_info"]
    notification = (
        event.get("notification_target") or webhook.get("notification_target") or {}
    )
    if isinstance(notification, dict) and notification.get("type") == "registry":
        return False
    return isinstance(webhook.get("pr_number"), int)


def _confirm_token_from_event(event: dict[str, Any]) -> str | None:
    token = event.get("consumed_confirm_token") or event.get("confirm_token")
    return token if isinstance(token, str) and token else None


def _intent_record_matches_event(record: dict[str, Any], event: dict[str, Any]) -> bool:
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return False
    trigger_id = webhook.get("trigger_id")
    pr_number = webhook.get("pr_number")
    action = event.get("action") or webhook.get("action")
    if (
        not isinstance(trigger_id, str)
        or not isinstance(pr_number, int)
        or not isinstance(action, str)
        or not action
    ):
        return False
    return intent_record_matches_current_request(
        record,
        trigger_id=trigger_id,
        pr_number=pr_number,
        action=action,
    )


def _event_with_recovered_intent_metadata(event: dict[str, Any]) -> dict[str, Any]:
    token = _confirm_token_from_event(event)
    if token is None:
        return event
    needs_record = not isinstance(event.get("requested_comment_id"), int) or not isinstance(
        event.get("intent_comment_id"), int
    )
    needs_body = not isinstance(event.get("requested_comment_body"), str)
    if not needs_record and not needs_body:
        return event
    record = get_intent_record(token)
    if not record or not _intent_record_matches_event(record, event):
        return event
    recovered: dict[str, Any] = {}
    if not isinstance(event.get("requested_comment_id"), int) and isinstance(
        record.get("requested_comment_id"), int
    ):
        recovered["requested_comment_id"] = record["requested_comment_id"]
    if not isinstance(event.get("intent_comment_id"), int) and isinstance(
        record.get("intent_comment_id"), int
    ):
        recovered["intent_comment_id"] = record["intent_comment_id"]
    if not isinstance(event.get("requested_comment_body"), str) and isinstance(
        record.get("requested_comment_body"), str
    ):
        recovered["requested_comment_body"] = record["requested_comment_body"]
    if not recovered:
        return event
    return {**event, **recovered}


def _cleanup_terminal_mutation_comments_once(
    client: GitHubClient,
    repo: str,
    pr: int,
    event: dict[str, Any],
) -> None:
    """Delete the request and the confirmation. The prompt is now the comment of the run."""
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        raise TypeError("mutation cleanup requires webhook_info")
    if str(event.get("action") or webhook.get("action") or "") not in {
        "apply",
        "destroy",
    }:
        return
    explicit_ids = [
        webhook.get("comment_id") if isinstance(webhook.get("comment_id"), int) else None,
        event.get("requested_comment_id")
        if isinstance(event.get("requested_comment_id"), int)
        else None,
    ]
    delete_acknowledged_command_comments(client, repo, explicit_ids)
    stale_token = _confirm_token_from_event(event)
    if stale_token is not None:
        delete_stale_confirm_token_comments(
            client,
            repo,
            pr,
            stale_token,
            exclude_comment_ids={
                comment_id
                for comment_id in explicit_ids
                if isinstance(comment_id, int)
            },
            should_delete_body=lambda body: body_is_confirm_intent_comment(
                body, stale_token
            ),
        )


def _cleanup_terminal_mutation_comments(
    client: GitHubClient,
    repo: str,
    pr: int,
    event: dict[str, Any],
) -> None:
    for attempt in range(_TERMINAL_CLEANUP_ATTEMPTS):
        try:
            _cleanup_terminal_mutation_comments_once(client, repo, pr, event)
            return
        except requests.RequestException:
            if attempt == _TERMINAL_CLEANUP_ATTEMPTS - 1:
                raise
            time.sleep(_TERMINAL_CLEANUP_RETRY_SECONDS)
    raise RuntimeError("terminal mutation cleanup retry loop exhausted")


def _folder_submission(run_id: str, folder: str, row: dict[str, Any] | None) -> dict[str, Any]:
    """Return the recorded executor submission of this attempt. A folder without a row has its last one."""
    from src.platform.aws.run_registry import get_folder_submission

    if row is None:
        # Only an expired credential gives a second attempt.
        return get_folder_submission(run_id, folder, 1) or get_folder_submission(run_id, folder, 0) or {}
    submission = get_folder_submission(run_id, folder, int(row.get("attempt") or 0)) or {}
    return submission if submission.get("execution_id") == row.get("execution_id") else {}


def _verified_mutation_files(
    event: dict[str, Any], folder: str, row: dict[str, Any], action: str
) -> tuple[frozenset[str], str | None, str | None]:
    """Return the verified files, the source plan run and the key of its plan text for one recorded attempt.

    A file counts only when the recorded manifest lists it and its bytes still match.
    """
    webhook = event["webhook_info"]
    commit_hash, run_id = webhook.get("commit_hash") or "", _resolve_run_id(event)
    scoped_pr, _ = _scoped_pr_context(run_id, webhook["pr_number"], action)
    scope = {"repo_name": webhook["repo_name"], "folder": folder, "action": action, "pr_number": scoped_pr}
    manifest = _verified_manifest(row, run_id=run_id, commit_hash=commit_hash, **scope)
    if manifest is None:
        return frozenset(), None, None
    source_run_id = _source_plan_run_id({}, manifest)
    names = {"manifest.json"}
    prefix = _artifact_list_prefix(run_id=run_id, **scope)
    checksums = _unexpired_checksums(manifest, prefix)
    wanted = frozenset({"plan-show.out", f"{action}.out"}) & checksums.keys()
    try:
        texts = list_text_prefix(
            os.environ["TMP_BUCKET_NAME"], prefix, MAX_ARTIFACT_BYTES, ALLOWED_ARTIFACT_CONTENT_TYPES, wanted, checksums
        )
        names |= {name for name in wanted & texts.keys() if not texts[name].startswith("[artifact rejected:")}
    except (BotoCoreError, ClientError) as error:
        logger.warning("folder files not read: %s", type(error).__name__, extra={"run_id": run_id, "folder": folder})
    source = None
    if "plan-show.out" not in names and source_run_id:
        source = _fetch_source_plan_text(source_run_id=source_run_id, commit_hash=commit_hash, **scope)
    return frozenset(names), source_run_id, source[0] if source else None


def _stopped_folder_links(
    event: dict[str, Any], folder: str, row: dict[str, Any] | None, submission: dict[str, Any], action: str
) -> str:
    """Collect what is recorded about one folder. Each part is left out when it cannot be read or verified."""
    webhook, run_id = event["webhook_info"], _resolve_run_id(event)
    names: frozenset[str] = frozenset()
    source_run_id = approved_plan_key = codebuild_url = None
    try:
        if row:
            names, source_run_id, approved_plan_key = _verified_mutation_files(event, folder, row, action)
    except (BotoCoreError, ClientError) as error:
        logger.warning("folder manifest not read: %s", type(error).__name__, extra={"run_id": run_id, "folder": folder})
    from src.platform.aws.run_registry import get_folder_submission

    recorded_submission = submission
    if not recorded_submission and row:
        attempt = int(row.get("attempt") or 0)
        try:
            recorded_submission = get_folder_submission(run_id, folder, attempt) or {}
        except (BotoCoreError, ClientError) as error:
            logger.warning(
                "folder submission not read for links: %s",
                type(error).__name__,
                extra={"run_id": run_id, "folder": folder},
            )
            recorded_submission = {}
    submission_matches_row = bool(
        recorded_submission
        and (not row or recorded_submission.get("execution_id") == row.get("execution_id"))
    )
    submission_for_target = submission
    if submission and row and not submission_matches_row:
        target_only = submission.get("execution_target")
        submission_for_target = (
            {"execution_target": target_only} if target_only in {"lambda", "codebuild"} else {}
        )
    execution_target = _recorded_execution_target(submission_for_target, row)
    if (
        execution_target is None
        and recorded_submission.get("codebuild_build_id")
        and row
        and row.get("status") not in {"skipped", "not_applicable"}
    ):
        execution_target = "codebuild"
    try:
        if execution_target == "codebuild" and (
            recorded_submission or (row and row.get("status") not in {"skipped", "not_applicable"})
        ):
            probe = {
                "execution_id": (row or {}).get("execution_id")
                or recorded_submission.get("execution_id"),
            }
            if submission_matches_row:
                probe["codebuild_build_id"] = recorded_submission.get("codebuild_build_id")
            codebuild_url = _mutation_codebuild_url(
                probe,
                execution_target=execution_target,
            )
    except (BotoCoreError, ClientError) as error:
        logger.warning("folder build not read: %s", type(error).__name__, extra={"run_id": run_id, "folder": folder})
    return stopped_folder_links(
        action=action,
        folder=folder,
        account_id=str((row or submission).get("account_id") or ""),
        source_plan_run_id=source_run_id,
        codebuild_url=codebuild_url,
        approved_plan_key=approved_plan_key,
        verified_names=names,
        repo_name=webhook["repo_name"],
        run_id=run_id,
        pr_number=_scoped_pr_context(run_id, webhook["pr_number"], action)[0],
        tmp_bucket=os.environ.get("TMP_BUCKET_NAME", ""),
        region=_aws_region(),
        hub_account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        identity_center_start_url=os.environ.get("AWS_CONSOLE_START_URL") or None,
        identity_center_role_name=os.environ.get("AWS_CONSOLE_ROLE_NAME") or None,
        execution_target=execution_target,
    )


def _stopped_mutation_links(
    event: dict[str, Any], folders: list[str], rows: list[dict[str, Any]], action: str
) -> tuple[dict[str, str], frozenset[str], dict[str, str]]:
    """Return folder links, unsubmitted sends, and the executor named in recorded submissions.

    The result of the run must be posted even when nothing here can be read.
    """
    by_folder = {str(row.get("folder")): row for row in rows if not is_config_failure(row)}
    links: dict[str, str] = {}
    submitted = set()
    execution_targets: dict[str, str] = {}
    for folder in shown_stopped_folders(folders, rows):
        row = by_folder.get(folder)
        try:
            submission = _folder_submission(_resolve_run_id(event), folder, row)
        except (BotoCoreError, ClientError) as error:
            logger.warning("folder submission not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
            submission = {}
        recorded = _recorded_execution_target(submission, row)
        if recorded is not None:
            execution_targets[folder] = recorded
        if submission and row is None:
            submitted.add(folder)
        try:
            text = _stopped_folder_links(event, folder, row, submission, action)
        except ValueError as error:
            # A wrong console setting also stops the normal comment, and then this one must still appear.
            logger.warning("folder links not built: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
            continue
        if text:
            links[folder] = text
    return links, frozenset(submitted), execution_targets


def _post_run_failure(
    client: GitHubClient,
    event: dict[str, Any],
    *,
    action: str,
    failed_step: str,
    failure_label: str,
    rows: list[dict[str, Any]] | None,
    reason: str | None,
    delivery: GitHubDelivery | None = None,
) -> str:
    """Post the one comment of a run that stopped before its normal result."""
    webhook = event["webhook_info"]
    run_id = _resolve_run_id(event)
    step_index = webhook.get("pipeline_step_index")
    folders = [folder for folder in event.get("folders") or [] if isinstance(folder, str)]
    links: dict[str, str] = {}
    submitted: frozenset[str] = frozenset()
    stopped_execution_targets: dict[str, str] = {}
    if action in {"apply", "destroy"} and rows is not None and folders_started(failed_step):
        links, submitted, stopped_execution_targets = _stopped_mutation_links(
            event, folders, rows, action
        )
    body = pipeline_failure_comment(
        action=action,
        failed_step=failed_step,
        failure_label=failure_label,
        folders=folders,
        rows=rows,
        reason=reason,
        console_url=_console_url(event.get("execution_arn")),
        pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
        pipeline_step=step_index if type(step_index) is int else None,
        links=links,
        submitted=submitted,
        execution_targets=stopped_execution_targets,
    )
    mutation = action in MUTATION_ACTIONS
    body = _with_command_context(event, body, run_id=run_id, comments_removed=mutation)
    bounded_reason = redact_and_bound_terminal_evidence(reason)
    safe_error = bounded_reason if isinstance(bounded_reason, str) and bounded_reason else failure_label
    if mutation:
        mutation_comment = _mutation_comment(client, event)
        if delivery is not None:
            delivery.mutation_show("mutation_show_stop", mutation_comment.show_stop, body)
        else:
            mutation_comment.show_stop(body)
    elif delivery is not None:
        delivery.unmanaged_repost(
            _delete_and_repost_unmanaged,
            client,
            webhook["repo_name"],
            webhook["pr_number"],
            body,
        )
    else:
        _delete_and_repost_unmanaged(client, webhook["repo_name"], webhook["pr_number"], body)
    return safe_error


def _publish_stopped_statuses(event: dict[str, Any], action: str, rows: list[dict[str, Any]]) -> None:
    """Report the folders that this run started. Another run may hold the others and reports them itself."""
    webhook, run_id = event["webhook_info"], _resolve_run_id(event)
    statuses = CommitStatusPublisher(
        repo_name=webhook["repo_name"], commit_hash=webhook.get("commit_hash") or "", action=action, run_id=run_id,
        read_token=lambda: get_commit_status_token(event["settings"]["ssm_openci_tf_github_token"]),
    )
    recorded = {row["folder"] for row in rows if not is_config_failure(row)}
    for folder in event.get("folders") or []:
        try:
            started = folder in recorded or bool(_folder_submission(run_id, folder, None))
        except (BotoCoreError, ClientError) as error:
            logger.warning("folder submission not read: %s", type(error).__name__, extra={"run_id": run_id})
            return
        if started:
            statuses.publish_stopped(folder)


def _render_pipeline_failure(event: dict[str, Any]) -> dict[str, Any]:
    event = _event_with_recovered_intent_metadata(event)
    run_id = _resolve_run_id(event)
    defer_publication = event.get("defer_github_publication") is True
    failure = redact_and_bound_terminal_evidence(event.get("pipeline_failure"))
    if not isinstance(failure, dict):
        raise TypeError("pipeline_failure is required")
    failed_step = failure.get("failed_step")
    if not isinstance(failed_step, str) or not failed_step:
        raise ValueError("pipeline_failure.failed_step is required")
    action = failure.get("action")
    if action is None:
        failure_label = failed_step
    elif isinstance(action, str) and action:
        failure_label = f"{failed_step} ({action})"
    else:
        raise ValueError("pipeline_failure.action must be a non-empty string when present")
    webhook_for_action = event.get("webhook_info")
    event_action = str(
        event.get("action")
        or (webhook_for_action.get("action") if isinstance(webhook_for_action, dict) else "")
        or ""
    )
    outcomes = [_outcome(item) for item in event.get("outcomes", []) if isinstance(item, dict)]
    skipped_items = [item for item in event.get("skipped", []) if isinstance(item, dict)]
    safe_error = failure_label
    statuses_delivered = True
    if _uses_github_pr(event):
        webhook = event["webhook_info"]
        repo, pr = webhook["repo_name"], webhook["pr_number"]
        commit_hash = webhook.get("commit_hash") or ""
        token = get_github_token(event["settings"]["ssm_openci_tf_github_token"])
        client = GitHubClient(token)
        delivery = GitHubDelivery(record=defer_publication)
        rows = _load_folder_rows(event)
        stop_reason = _recorded_stop_reason(event)
        safe_error = _post_run_failure(
            client,
            event,
            action=event_action,
            failed_step=failed_step,
            failure_label=failure_label,
            rows=rows,
            reason=stop_reason,
            delivery=delivery if defer_publication else None,
        )
        if event_action in MANAGED_COMMENT_ACTIONS:
            if defer_publication:
                delivery.call_void(
                    "delete_pending_comments", _delete_pending_comments, client, repo, pr, run_id
                )
            else:
                _delete_pending_comments(client, repo, pr, run_id)
        if defer_publication:
            delivery.call_void(
                "delete_transient_status_comment",
                _delete_transient_status_comment,
                client,
                repo,
                pr,
                run_id,
            )
            delivery.call_void(
                "cleanup_terminal_mutation_comments",
                _cleanup_terminal_mutation_comments,
                client,
                repo,
                pr,
                event,
            )
        else:
            _delete_transient_status_comment(client, repo, pr, run_id)
            _cleanup_terminal_mutation_comments(client, repo, pr, event)
        if rows is not None and folders_started(failed_step) and event_action in {"plan", "plan_destroy"}:
            _publish_stopped_statuses(event, event_action, rows)
        if defer_publication:
            if not isinstance(commit_hash, str) or len(commit_hash) != 40:
                raise ValueError("commit_hash is required for deferred publication")
            deferred = _complete_deferred_github_publication(
                event,
                repo=repo,
                pr=pr,
                run_id=run_id,
                commit_hash=commit_hash,
                action=event_action or "plan",
                delivery=delivery,
                outcomes=outcomes,
                skipped=skipped_items,
                execution_failed=True,
                statuses_delivered=statuses_delivered,
                release_all_locks=True,
                terminal_override="failed",
                error=safe_error,
            )
            return {
                **deferred,
                "pipeline_failure_rendered": False,
                "failed_step": failed_step,
            }
    if defer_publication:
        raise ValueError("defer_github_publication requires a pull request target")
    return {"pipeline_failure_rendered": True, "failed_step": failed_step}


def _normalization_state(event: dict[str, Any], purpose: str) -> dict[str, Any]:
    state = event.get("state")
    if not isinstance(state, dict):
        raise TypeError(f"{purpose} requires state")
    return state


def _normalize_folder_execution(event: dict[str, Any]) -> dict[str, object]:
    """Collapse one nested execution envelope into a bounded Map outcome."""
    state = _normalization_state(event, "folder outcome normalization")
    folder = state["folder"]
    account_id = state["account_id"]
    execution_id = state["execution_id"]
    attempt = state["attempt"]
    step_index = state.get("step_index") if isinstance(state.get("step_index"), int) else None
    if "child_execution" not in state:
        outcome = build_outer_map_outcome(
            folder=folder,
            account_id=account_id,
            execution_id=execution_id,
            status="infrastructure_error",
            succeeded=False,
            error="nested execution failed",
            attempt=attempt,
            step_index=step_index,
        )
    elif isinstance(state["child_execution"], dict):
        output = state["child_execution"].get("Output")
        child_execution_id = output.get("exec_id") if isinstance(output, dict) else None
        if isinstance(child_execution_id, str) and child_execution_id:
            outcome = build_outer_map_outcome(
                folder=folder,
                account_id=account_id,
                execution_id=child_execution_id,
                output=output,
                step_index=step_index,
            )
        else:
            outcome = build_outer_map_outcome(
                folder=folder,
                account_id=account_id,
                execution_id=execution_id,
                status="infrastructure_error",
                succeeded=False,
                error="malformed child execution output",
                attempt=attempt,
                step_index=step_index,
            )
    else:
        outcome = build_outer_map_outcome(
            folder=folder,
            account_id=account_id,
            execution_id=execution_id,
            status="infrastructure_error",
            succeeded=False,
            error="malformed child execution output",
            attempt=attempt,
            step_index=step_index,
        )
    validate_outer_map_outcome(outcome)
    return outcome


def _normalize_config_resolution_error(event: dict[str, Any]) -> dict[str, Any]:
    """Build the bounded render input for a caught configuration error."""
    state = _normalization_state(event, "configuration error normalization")
    outcome: dict[str, object] = {
        "folder": "config",
        "status": "infrastructure_error",
        "error": "configuration resolution failed",
    }
    validate_outer_map_outcome(outcome)
    return {
        "webhook_info": state["webhook_info"],
        "settings": state["settings"],
        "run_id": state["run_id"],
        "notification_target": state["notification_target"],
        "action": state["action"],
        "deadline_at": state.get("deadline_at"),
        "config_resolution_failed": True,
        "steps": state.get("steps", []),
        "step_index": state.get("step_index", 0),
        "step_count": state.get("step_count", 0),
        "outcomes": [outcome],
        "skipped": [],
        "no_op_reason": None,
        "folders": state.get("folders", []),
        "all_flag": state.get("all_flag", False),
        "affected_flag": state.get("affected_flag", False),
        "requested_comment_id": state.get("requested_comment_id"),
        "requested_comment_body": state.get("requested_comment_body"),
        "intent_comment_id": state.get("intent_comment_id"),
        "consumed_confirm_token": state.get("consumed_confirm_token"),
        "confirm_token": state.get("confirm_token"),
        "pipeline_plan_focus": state.get("pipeline_plan_focus"),
        "pipeline_mutation_plan_first": state.get("pipeline_mutation_plan_first"),
        "pending_mutation_action": state.get("pending_mutation_action"),
    }


def _finish_report_all_pointer_publication(
    run_id: str,
    *,
    commit_hash: str,
    repo_name: str,
    pr_number: int,
    terminal: str,
) -> None:
    """Publish the report-all execution pointer once GitHub delivery is already marked complete."""
    from src.platform.aws.run_registry.runs import (
        get_run_publication_pending,
        mark_publication_report_pointer_published,
    )

    pending = get_run_publication_pending(run_id)
    if pending and pending.get("report_pointer_published_at"):
        return
    _publish_report_all_pointer(
        repo_name=repo_name,
        pr_number=pr_number,
        run_id=run_id,
        terminal=terminal,
    )
    mark_publication_report_pointer_published(run_id, commit_hash=commit_hash)


def _finish_publication_checkpoint_credit(
    run_id: str,
    commit_hash: str,
    bundle: dict[str, Any],
) -> None:
    """Grant pipeline checkpoint credit once per delivered bundle, including retried delivery steps."""
    if publication_checkpoint_credit_recorded(run_id, commit_hash=commit_hash):
        return
    outcomes = bundle.get("outcomes")
    if not isinstance(outcomes, list):
        outcomes = []
    skipped_items = list(bundle.get("skipped") or [])
    terminal = str(bundle.get("terminal") or _terminal_status(outcomes, skipped_items))
    action = str(bundle.get("action") or "plan")
    if action not in {"apply", "destroy"} or terminal != "succeeded":
        return
    grant_pipeline_checkpoint_from_publication_bundle(bundle, run_id=run_id)
    record_publication_checkpoint_credit(run_id, commit_hash=commit_hash)


def _deliver_pending_github_publication(event: dict[str, Any]) -> dict[str, Any]:
    """Retry only bounded GitHub delivery for a run whose outcomes are already persisted."""
    if not _uses_github_pr(event):
        raise ValueError("publish_pending_github_pr requires a pull request target")
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME") or not os.environ.get("TMP_BUCKET_NAME"):
        raise ValueError("publication delivery requires registry and tmp bucket")
    run_id = _resolve_run_id(event)
    webhook = event["webhook_info"]
    commit_hash = webhook.get("commit_hash") or ""
    if not isinstance(commit_hash, str) or len(commit_hash) != 40:
        raise ValueError("commit_hash is required for publication delivery")
    if publication_already_delivered(run_id, commit_hash=commit_hash):
        loaded = load_delivered_publication_bundle(run_id, commit_hash=commit_hash)
        if loaded is not None:
            _, delivered_bundle = loaded
            _finish_publication_checkpoint_credit(run_id, commit_hash, delivered_bundle)
            if delivered_bundle.get("report_all") is True:
                pr_number = webhook.get("pr_number")
                if not isinstance(pr_number, int):
                    raise TypeError("pr_number is required")
                outcomes = delivered_bundle.get("outcomes")
                if not isinstance(outcomes, list):
                    outcomes = []
                skipped_items = list(delivered_bundle.get("skipped") or [])
                terminal = str(
                    delivered_bundle.get("terminal") or _terminal_status(outcomes, skipped_items)
                )
                _finish_report_all_pointer_publication(
                    run_id,
                    commit_hash=commit_hash,
                    repo_name=webhook["repo_name"],
                    pr_number=pr_number,
                    terminal=terminal,
                )
        return {"publication_delivered": True, "rendered": True, "idempotent": True}
    event = _event_with_recovered_intent_metadata(event)
    _pending, bundle = load_pending_for_delivery(run_id, event)
    snapshot = bundle["event_snapshot"]
    deliver_event = {**snapshot, "run_id": run_id}
    repo = webhook["repo_name"]
    pr = webhook["pr_number"]
    if not isinstance(pr, int):
        raise TypeError("pr_number is required")
    token = get_github_token(deliver_event["settings"]["ssm_openci_tf_github_token"])
    client = GitHubClient(token)
    with delivery_github_error_mapping(client):
        return _replay_pending_github_publication(
            client,
            event=event,
            deliver_event=deliver_event,
            bundle=bundle,
            run_id=run_id,
            webhook=webhook,
            commit_hash=commit_hash,
            repo=repo,
            pr=pr,
        )


def _replay_pending_github_publication(
    client: GitHubClient,
    *,
    event: dict[str, Any],
    deliver_event: dict[str, Any],
    bundle: dict[str, Any],
    run_id: str,
    webhook: dict[str, Any],
    commit_hash: str,
    repo: str,
    pr: int,
) -> dict[str, Any]:
    mutation = _mutation_comment(client, deliver_event)

    delivery_run_id = str(bundle.get("delivery_run_id") or run_id)
    delivery_commit_hash = commit_hash.lower()
    delivery_skip_started: dict[str, int | None] = {"id": None}

    def _bundle_with_delivery_skip_started() -> dict[str, Any]:
        started = delivery_skip_started["id"]
        if isinstance(started, int):
            return {**bundle, "skip_answer_started_id": started}
        return bundle

    def _capture_skip_answer_started_for_delivery() -> None:
        if delivery_skip_started["id"] is not None:
            return
        skip_run_id, command_comment_id, _, _ = _skip_retire_context_from_bundle(bundle)
        delivery_action = str(bundle.get("action") or deliver_event.get("action") or "plan")
        if not skip_run_id or delivery_action in MUTATION_ACTIONS:
            return
        delivery_skip_started["id"] = _skip_answer_started_comment_id(
            client,
            repo,
            pr,
            delivery_action,
            skip_run_id,
            command_comment_id,
        )

    def _delete_pending_comments_for_delivery(*args: Any, **kwargs: Any) -> None:
        _capture_skip_answer_started_for_delivery()
        _delete_pending_comments(client, *args, **kwargs)

    def _retire_answered_skip_notices_replay(*args: Any, **_kwargs: Any) -> None:
        if delivery_skip_started["id"] is None:
            _capture_skip_answer_started_for_delivery()
        _retire_answered_skip_notices_for_delivery(
            client,
            *args,
            bundle=_bundle_with_delivery_skip_started(),
        )

    _folder_urls, mutation_comment_id = replay_delivery_steps(
        bundle["steps"],
        delete_and_repost=lambda *args, **kwargs: _delete_and_repost_for_delivery(
            client,
            *args,
            **{
                **kwargs,
                "delivery_run_id": kwargs.get("delivery_run_id") or delivery_run_id,
                "delivery_commit_hash": delivery_commit_hash,
            },
        ),
        delete_and_repost_unmanaged=lambda *args, **kwargs: _delete_and_repost_unmanaged(
            client, *args, **kwargs
        ),
        void_ops={
            "delete_generated_comment": lambda *args, **kwargs: _delete_generated_comment_for_delivery(
                client,
                *args,
                **{
                    **kwargs,
                    "delivery_run_id": delivery_run_id,
                    "delivery_commit_hash": delivery_commit_hash,
                },
            ),
            "delete_pending_comments": lambda *args, **kwargs: _delete_pending_comments_for_delivery(
                *args, **kwargs
            ),
            "delete_transient_status_comment": lambda *args, **kwargs: _delete_transient_status_comment(
                client, *args, **kwargs
            ),
            "cleanup_terminal_mutation_comments": lambda *args, **kwargs: _cleanup_terminal_mutation_comments(
                client, *args, **kwargs
            ),
            "retire_answered_skip_notices": _retire_answered_skip_notices_replay,
            "delete_shared_aggregate": lambda *args, **kwargs: _delete_shared_aggregate(
                client, *args, **kwargs
            ),
            "delete_pipeline_plan_preview_placeholder": lambda *args, **kwargs: _delete_pipeline_plan_preview_placeholder_for_delivery(
                client,
                *args,
                **kwargs,
                delivery_run_id=delivery_run_id,
                delivery_commit_hash=delivery_commit_hash,
            ),
            "delete_acknowledged_command_comment": lambda *args, **kwargs: delete_acknowledged_command_comment(
                client, *args, **kwargs
            ),
        },
        mutation_ops={
            "mutation_show_result": mutation.show_result,
            "mutation_show_stop": mutation.show_stop,
            "mutation_show_progress": mutation.show_progress,
        },
    )
    delivery_action = str(bundle.get("action") or deliver_event.get("action") or "plan")
    if delivery_action not in MUTATION_ACTIONS:
        reconcile_bundle = _bundle_with_delivery_skip_started()
        reconciled = _delivery_answered_skip_folders(client, reconcile_bundle, repo, pr, delivery_action)
        if reconciled:
            skip_run_id, command_comment_id, holders, skip_answer_started_id = _skip_retire_context_from_bundle(
                reconcile_bundle
            )
            _retire_answered_skip_notices(
                client,
                repo,
                pr,
                delivery_action,
                reconciled,
                delivery_commit_hash,
                skip_run_id=skip_run_id,
                command_comment_id=command_comment_id,
                holders=holders,
                skip_answer_started_id=skip_answer_started_id,
            )
    for step in bundle["steps"]:
        if step.get("op") == "pipeline_aggregate_checkpoint" and os.environ.get("RUN_REGISTRY_TABLE_NAME"):
            from src.platform.aws.run_registry.pipeline_aggregate import save_pipeline_aggregate_state

            identity = step.get("identity")
            rows = step.get("checkpoint_rows")
            if isinstance(identity, dict) and isinstance(rows, list) and type(mutation_comment_id) is int:
                save_pipeline_aggregate_state(
                    **identity,
                    comment_id=mutation_comment_id,
                    checkpoint_rows=rows,
                )
    outcomes = bundle["outcomes"]
    skipped_items = list(bundle.get("skipped") or [])
    action = str(bundle.get("action") or deliver_event.get("action") or "plan")
    terminal = str(bundle.get("terminal") or _terminal_status(outcomes, skipped_items))
    if not complete_publication_delivery(run_id, commit_hash=commit_hash):
        return {"publication_delivered": False, "rendered": False, "stale": True}
    _finish_publication_checkpoint_credit(run_id, commit_hash, bundle)
    if bundle.get("report_all") is True:
        _finish_report_all_pointer_publication(
            run_id,
            commit_hash=commit_hash,
            repo_name=repo,
            pr_number=pr,
            terminal=terminal,
        )
    return {
        "execution_failed": bundle.get("execution_failed", terminal != "succeeded"),
        "rendered": True,
        "publication_delivered": True,
    }


def _release_folder_lock(
    table: Any, repo: str, event: dict[str, Any], outcome: dict[str, Any]
) -> None:
    folder = outcome.get("folder")
    holder = outcome.get("execution_id") or outcome.get("exec_id")
    if not isinstance(folder, str) or not isinstance(holder, str) or not holder:
        return
    if outcome.get("attempt") == 1:
        # Resolution locks the folder once, before the inner workflow can retry.
        holder = compose_execution_id(_resolve_run_id(event), folder, 0)
    run_lock.release(table, repo, folder, holder)


def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    logger.info("render handler invoked", extra={"action": event.get("action")})
    if event.get("publish_pending_github_pr") is True:
        return _deliver_pending_github_publication(event)
    if event.get("normalize_config_error") is True:
        return _normalize_config_resolution_error(event)
    if event.get("normalize_folder_outcome") is True:
        return _normalize_folder_execution(event)
    if event.get("pipeline_failure"):
        return _render_pipeline_failure(event)
    if event.get("placeholder"):
        return _render_placeholder(event)
    event = _event_with_recovered_intent_metadata(event)
    no_op_reason = _resolved_no_op_reason(event)
    if no_op_reason is not None:
        return _render_no_op(event, no_op_reason)
    webhook = event["webhook_info"]
    commit_hash = webhook.get("commit_hash") or ""
    action = event.get("action", "plan")
    outcomes = [_outcome(item) for item in event.get("outcomes", [])]
    skipped_items = list(event.get("skipped", []))
    seen_folders: set[str] = set()
    deduped_outcomes: list[dict[str, Any]] = []
    for outcome in outcomes:
        folder = str(outcome.get("folder") or "")
        if folder and folder not in seen_folders:
            seen_folders.add(folder)
            deduped_outcomes.append(outcome)
    outcomes = deduped_outcomes
    _load_folder_evidence(event, outcomes, action)
    render_items = outcomes + [_outcome(item) for item in skipped_items]
    pipeline_footer = _pipeline_mutation_footer(event, action, outcomes, skipped_items)
    if not _uses_github_pr(event):
        table = cast(Any, boto3.resource("dynamodb")).Table(
            os.environ["LOCKS_TABLE_NAME"]
        )
        repo = webhook["repo_name"]
        for outcome in outcomes:
            _release_folder_lock(table, repo, event, outcome)
        _update_run_registry(event, outcomes, action, skipped=skipped_items)
        terminal = _terminal_status(outcomes, skipped_items)
        return {
            "execution_failed": terminal != "succeeded",
            "registry_only": True,
            "rendered": True,
        }
    repo, pr = webhook["repo_name"], webhook["pr_number"]
    run_id = _resolve_run_id(event)
    scoped_pr, _ = _scoped_pr_context(
        run_id, pr if isinstance(pr, int) else None, action
    )
    console_url = _console_url(event.get("execution_arn"))
    token = get_github_token(event["settings"]["ssm_openci_tf_github_token"])
    client = GitHubClient(token)
    defer_publication = event.get("defer_github_publication") is True
    delivery = GitHubDelivery(record=defer_publication)
    mutation_comment = _mutation_comment(client, event)
    artifacts_by_folder: dict[str, dict[str, str]] = {}
    folder_urls: dict[str, str] = {}
    table = cast(Any, boto3.resource("dynamodb")).Table(os.environ["LOCKS_TABLE_NAME"])
    evidence = format_read_run_marker(run_id, commit_hash)
    pipeline_plan_focus = _pipeline_plan_focus_enabled(event)
    pipeline_mutation = _is_pipeline_mutation(event, action)
    pipeline = webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None
    # The gate of an apply reads this same status from the run row.
    run_succeeded = _terminal_status(outcomes, skipped_items) == "succeeded"
    config_stop = any(is_config_failure(item) for item in outcomes)
    skipped_run = any(item.get("status") == "in_progress" for item in render_items)
    unmerged_lookup = UnmergedApplyLookup(
        trigger_id=str(webhook.get("trigger_id") or ""),
        repo_name=repo,
        pr_number=pr,
        read_token=lambda: token,
    )
    command_comment_id = (
        webhook.get("comment_id") if type(webhook.get("comment_id")) is int else None
    )
    skip_holders = {
        str(item["folder"]): str(item["holder_run_id"])
        for item in skipped_items
        if isinstance(item.get("folder"), str) and isinstance(item.get("holder_run_id"), str)
    }
    pending_skip_keys = {
        str(item["folder"]): _folder_comment_key(action, str(item["folder"]))
        for item in skipped_items
        if isinstance(item.get("folder"), str)
    }
    skip_notice_preanswered: set[str] = set()
    if pending_skip_keys and not defer_publication:
        skip_notice_preanswered = set(
            _folders_answered_since(
                client,
                repo,
                pr,
                action,
                pending_skip_keys,
                commit_hash,
                run_id=run_id,
                command_comment_id=command_comment_id,
                holders=skip_holders,
            )
        )
    statuses = CommitStatusPublisher(
        repo_name=repo, commit_hash=commit_hash, action=action, run_id=run_id,
        read_token=lambda: get_commit_status_token(event["settings"]["ssm_openci_tf_github_token"]),
    )
    unmerged: dict[str, UnmergedApply] = {}
    unmerged_findings: list[UnmergedApplyFinding] = []
    source_plan_run_ids: dict[str, str | None] = {}
    mutation_results: list[tuple[dict[str, Any], str]] = []
    deferred_lock_releases: list[tuple[Any, str, dict[str, Any], dict[str, Any]]] = []
    single_folder_compact = (
        action in ("plan", "plan_destroy", "drift")
        and len(outcomes) == 1
        and not skipped_items
        and not pipeline_plan_focus
        and not pipeline_mutation
        and not _should_post_final_summary(action, render_items)
    )
    for outcome in render_items:
        folder = outcome["folder"]
        warning = ""
        manifest = None
        try:
            if _should_list_execution_artifacts(outcome):
                prefix = _artifact_list_prefix(
                    repo_name=repo,
                    run_id=run_id,
                    folder=folder,
                    action=action,
                    pr_number=pr if isinstance(pr, int) else None,
                )
                manifest = _verified_manifest(
                    outcome,
                    repo_name=repo,
                    run_id=run_id,
                    folder=folder,
                    action=action,
                    pr_number=pr if isinstance(pr, int) else None,
                    commit_hash=commit_hash,
                )
                checksums = _unexpired_checksums(manifest, prefix)
                # The comment of one folder links its apply or destroy log, so the log is checked too.
                log = {f"{action}.out"} if action in {"apply", "destroy"} and not pipeline_mutation else set()
                artifacts = list_text_prefix(
                    os.environ["TMP_BUCKET_NAME"],
                    prefix,
                    MAX_ARTIFACT_BYTES,
                    ALLOWED_ARTIFACT_CONTENT_TYPES,
                    PRINTED_ARTIFACTS | log,
                    checksums,
                )
                existing_names = _linked_names(
                    artifacts, checksums, action=action, trusted=manifest is not None,
                    failed=outcome.get("succeeded") is not True,
                )
            else:
                artifacts = {}
                existing_names = frozenset()
            artifacts_by_folder[folder] = artifacts
            validated_plan_metadata = _plan_artifact_metadata(
                outcome, action, webhook, run_id, pr_number=scoped_pr
            )
            approved_plan_pointer_key = None
            if validated_plan_metadata is not None and scoped_pr is not None:
                _, pointer_type = _scoped_pr_context(
                    run_id, pr if isinstance(pr, int) else None, action
                )
                if pointer_type is not None:
                    approved_plan_pointer_key = pr_pointer_key(
                        repo_name=repo,
                        pr_number=scoped_pr,
                        folder_path=folder,
                        pointer_type=pointer_type,
                    )
            if action not in {"apply", "destroy"} and outcome.get("succeeded") is True:
                earlier = unmerged_lookup.for_run_folder(
                    run_id, folder, int(outcome.get("attempt") or 0)
                )
                if earlier is not None:
                    unmerged[folder] = earlier
                    finding = UnmergedApplyFinding(
                        folder, earlier, plan_destroy_count(_human_plan_text(action, artifacts))
                    )
                    unmerged_findings.append(finding)
                    warning = unmerged_apply_warning(repo, [finding], action, brief=True)
            source_plan_run_id = (
                _source_plan_run_id(outcome, manifest)
                if action in {"apply", "destroy"}
                else None
            )
            source_plan_run_ids[folder] = source_plan_run_id
            if not pipeline_plan_focus and not pipeline_mutation:
                folder_body = _render_folder_body(
                    folder,
                    outcome,
                    artifacts,
                    action=action,
                    commit_hash=commit_hash,
                    console_url=console_url,
                    run_id=run_id,
                    repo=repo,
                    source_plan_run_id=source_plan_run_id,
                    pr_number=scoped_pr,
                    existing_names=existing_names,
                    approved_plan_pointer_key=approved_plan_pointer_key,
                    manifest=manifest,
                    warning=warning,
                    pipeline=pipeline,
                    run_succeeded=run_succeeded,
                    include_compact_summary=single_folder_compact,
                    folder_urls=folder_urls or None,
                )
                if action in MUTATION_ACTIONS:
                    mutation_results.append((outcome, folder_body))
                else:
                    # Another run holds a busy folder, so its comment stays.
                    busy = outcome.get("status") == "in_progress"
                    if busy and action == "report":
                        # A report comment has no command line, and the reader has to see the commit.
                        folder_body += f"\n\n{command_commit(commit_hash)}"
                    if busy and folder in skip_notice_preanswered:
                        pass
                    else:
                        comment_id = delivery.delete_and_repost(
                            _delete_and_repost,
                            client,
                            repo,
                            pr,
                            _with_command_context(
                                event,
                                folder_body,
                                run_id=run_id,
                                comments_removed=True,
                                account_id=str(outcome.get("account_id") or "")
                                if isinstance(outcome.get("account_id"), str)
                                else None,
                            ),
                            action,
                            _skip_notice_key(folder)
                            if busy
                            else _folder_comment_key(action, folder, config_failed=is_config_failure(outcome)),
                            evidence=evidence,
                        )
                        if defer_publication and delivery.last_comment_ref is not None:
                            folder_urls[folder] = publication_ref_url(
                                repo, pr, delivery.last_comment_ref
                            )
                        else:
                            folder_urls[folder] = comment_url(repo, pr, comment_id)
            status_target = (
                pull_request_url(repo, pr)
                if defer_publication
                else folder_urls.get(folder)
            )
            statuses.publish(
                outcome, plan_text=_human_plan_text(action, artifacts), verified=manifest is not None,
                target_url=status_target,
            )
        finally:
            if defer_publication:
                deferred_lock_releases.append((table, repo, event, outcome))
            else:
                _release_folder_lock(table, repo, event, outcome)
    busy = next((item["busy"] for item in outcomes if item.get("busy")), None)
    if action in MUTATION_ACTIONS and busy:
        # No folder started, so the stored pipeline results and the preview stay as they are.
        body = busy_folder_comment(
            busy, action=action, folders=[str(folder) for folder in event.get("folders") or []],
            pipeline=pipeline, pipeline_step=webhook.get("pipeline_step_index"), console_url=console_url,
        )
        delivery.mutation_show(
            "mutation_show_result",
            mutation_comment.show_result,
            _with_command_context(event, body, run_id=run_id, comments_removed=True, include_account=False),
        )
    elif pipeline_mutation and config_stop:
        # No step ran, so the stored results of the pipeline and the preview stay as they are.
        _post_run_failure(
            client,
            event,
            action=action,
            failed_step="ValidateAndResolve",
            failure_label="ValidateAndResolve",
            rows=[],
            reason=next(str(item.get("error")) for item in outcomes if is_config_failure(item)),
        )
    elif pipeline_mutation:
        aggregate_body, checkpoint_rows, prior_comment_id = _pipeline_mutation_aggregate_body(
            event,
            action=action,
            outcomes=outcomes,
            artifacts_by_folder=artifacts_by_folder,
            footer=pipeline_footer,
            source_plan_run_id=source_plan_run_ids.get(outcomes[0]["folder"]),
        )
        identity = _pipeline_aggregate_identity(event, action)
        delivery.call_void(
            "delete_pipeline_plan_preview_placeholder",
            _delete_pipeline_plan_preview_placeholder,
            client,
            repo,
            pr,
            action,
        )
        # Each step is its own run with its own comment. The comments of earlier steps stay as history.
        comment_id = delivery.mutation_show(
            "mutation_show_result",
            mutation_comment.show_result,
            aggregate_body,
        )
        delivery.call_void(
            "delete_shared_aggregate",
            _delete_shared_aggregate,
            client,
            repo,
            pr,
            action,
            prior_comment_id,
        )
        if (
            not defer_publication
            and identity is not None
            and os.environ.get("RUN_REGISTRY_TABLE_NAME")
        ):
            from src.platform.aws.run_registry.pipeline_aggregate import (
                save_pipeline_aggregate_state,
            )

            save_pipeline_aggregate_state(
                **identity,
                comment_id=comment_id,
                checkpoint_rows=checkpoint_rows,
            )
        elif defer_publication and identity is not None:
            delivery.note(
                "pipeline_aggregate_checkpoint",
                identity=identity,
                checkpoint_rows=checkpoint_rows,
                prior_comment_id=prior_comment_id,
            )
    elif action in MUTATION_ACTIONS:
        delivery.mutation_show(
            "mutation_show_result",
            mutation_comment.show_result,
            _mutation_result_body(event, mutation_results, source_plan_run_ids),
        )
    elif pipeline_plan_focus:
        steps = event.get("steps") if isinstance(event.get("steps"), list) else None
        preview_warning = unmerged_apply_warning(repo, unmerged_findings, action, brief=True)
        preview_body = pipeline_plan_preview_comment(
            outcomes,
            artifacts_by_folder,
            action=action,
            steps=steps,
            pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
            last_step=_pipeline_progress(event, action) if webhook.get("pipeline") else None,
            notice_chars=len(preview_warning),
            run_id=run_id,
        )
        if preview_warning:
            preview_body = attach_unmerged_warning_in_details(preview_body, preview_warning)
        delivery.delete_and_repost(
            _delete_and_repost,
            client,
            repo,
            pr,
            _with_command_context(
                event,
                preview_body,
                run_id=run_id,
                comments_removed=True,
                include_account=False,
                include_source_plan_run_id=False,
                include_metadata=False,
            ),
            action,
            "all",
            report_all=_summary_uses_report_all(action),
            emit_marker=should_emit_comment_object_marker(action, terminal=True),
            evidence=evidence,
        )
    # A configuration stop has its own comment. The shared list may hold the results of another run.
    elif not config_stop and _should_post_final_summary(action, render_items):
        commit_line = f"\n\n{command_commit(commit_hash)}" if skipped_run and action == "report" else ""
        summary_body = summary(
            render_items,
            artifacts_by_folder,
            action=action,
            folder_urls=folder_urls,
            commit_hash=commit_hash,
            console_url=console_url,
            steps=event.get("steps") if isinstance(event.get("steps"), list) else None,
            pipeline=pipeline,
            run_succeeded=run_succeeded,
        ) + commit_line
        if skipped_run:
            summary_body = strip_shared_skip_list_busy_advice(summary_body)
        delivery.delete_and_repost(
            _delete_and_repost,
            client,
            repo,
            pr,
            _with_command_context(
                event,
                summary_body,
                run_id=run_id,
                comments_removed=True,
                include_account=False,
                include_source_plan_run_id=False,
            ),
            action,
            SKIPPED_LIST if skipped_run else "all",
            report_all=_summary_uses_report_all(action) and not skipped_run,
            emit_marker=should_emit_comment_object_marker(action, terminal=True),
            evidence=evidence,
        )
    # A run that stopped or skipped a folder did not post the shared list, so it may not delete it.
    elif not skipped_run and not config_stop:
        delivery.call_void(
            "delete_generated_comment",
            _delete_generated_comment,
            client,
            repo,
            pr,
            action,
            "all",
            report_all=_summary_uses_report_all(action),
        )
    skip_answer_command_id = (
        webhook.get("comment_id") if type(webhook.get("comment_id")) is int else None
    )
    skip_answer_holders = {
        str(item["folder"]): str(item["holder_run_id"])
        for item in skipped_items
        if item.get("holder_run_id")
    }
    skip_answer_started_id: int | None = None
    if (
        skipped_run
        and action not in MUTATION_ACTIONS
        and run_id
        and not defer_publication
    ):
        skip_answer_started_id = _skip_answer_started_comment_id(
            client, repo, pr, action, run_id, skip_answer_command_id
        )
    answered = [str(item["folder"]) for item in outcomes if not is_config_failure(item) and item.get("status") != "in_progress"]
    if skipped_run:
        if not defer_publication:
            busy_folders = [str(item["folder"]) for item in render_items if item.get("status") == "in_progress"]
            answered += _folders_answered_since(
                client,
                repo,
                pr,
                action,
                {folder: _folder_comment_key(action, folder) for folder in busy_folders},
                commit_hash,
                run_id=run_id,
                command_comment_id=skip_answer_command_id,
                holders=skip_answer_holders,
                skip_answer_started_id=skip_answer_started_id,
            )
        delivery.call_void(
            "delete_pending_comments",
            _delete_pending_comments,
            client,
            repo,
            pr,
            run_id,
        )
    if answered and action not in MUTATION_ACTIONS:
        retire_skip_kwargs: dict[str, Any] = {
            "skip_run_id": run_id,
            "command_comment_id": skip_answer_command_id,
            "holders": skip_answer_holders,
        }
        if skip_answer_started_id is not None:
            retire_skip_kwargs["skip_answer_started_id"] = skip_answer_started_id
        delivery.call_void(
            "retire_answered_skip_notices",
            _retire_answered_skip_notices,
            client,
            repo,
            pr,
            action,
            answered,
            commit_hash,
            **retire_skip_kwargs,
        )
    if action in MUTATION_ACTIONS:
        # A run that started before an upgrade can have progress comments in the older layout.
        delivery.call_void("delete_pending_comments", _delete_pending_comments, client, repo, pr, run_id)
        delivery.call_void(
            "delete_transient_status_comment",
            _delete_transient_status_comment,
            client,
            repo,
            pr,
            run_id,
        )
        delivery.call_void(
            "cleanup_terminal_mutation_comments",
            _cleanup_terminal_mutation_comments,
            client,
            repo,
            pr,
            event,
        )
    terminal = _terminal_status(outcomes, skipped_items)
    if defer_publication:
        execution_failed = terminal != "succeeded"
        terminal_error: str | None = None
        if execution_failed:
            for item in outcomes:
                if item.get("succeeded") is False or str(item.get("status") or "") in {
                    "failed",
                    "infrastructure_error",
                }:
                    bounded = redact_and_bound_terminal_evidence(item.get("error"))
                    if isinstance(bounded, str) and bounded:
                        terminal_error = bounded
                        break
        blocked = action in MUTATION_ACTIONS and bool(busy)
        return _complete_deferred_github_publication(
            event,
            repo=repo,
            pr=pr,
            run_id=run_id,
            commit_hash=commit_hash,
            action=action,
            delivery=delivery,
            outcomes=outcomes,
            skipped=skipped_items,
            execution_failed=execution_failed,
            statuses_delivered=True,
            unmerged=unmerged,
            deferred_lock_releases=deferred_lock_releases,
            error=terminal_error,
            blocked=blocked if blocked else None,
            skip_answer_started_id=skip_answer_started_id,
        )
    _update_run_registry(event, outcomes, action, skipped=skipped_items, unmerged=unmerged)
    if action == "report" and isinstance(pr, int):
        _publish_report_all_pointer(
            repo_name=repo,
            pr_number=pr,
            run_id=run_id,
            terminal=terminal,
        )
    logger.info("render handler completed", extra={"run_id": run_id, "action": action})
    return {"execution_failed": terminal != "succeeded", "rendered": True}
