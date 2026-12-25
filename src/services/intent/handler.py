# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Intent create/confirm Lambda handlers for the outer state machine."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

import requests
from botocore.exceptions import BotoCoreError, ClientError

from src.core.errors import LockHeldError
from src.core.logging import get_logger
from src.domain.formatters.artifacts import (
    bound_comment,
    closed_pr_rejection_comment,
    command_context_block,
)
from src.domain.formatters.command_text import normalized_command_context_line
from src.domain.formatters.intent import intent_failure_comment, intent_success_comment
from src.domain.github.comment_object_id import body_is_confirm_intent_comment
from src.domain.intent.models import (
    IntentGateFailure,
    IntentRecord,
    intent_record_matches_current_request,
)
from src.platform.aws.intent_registry import IntentRegistryError
from src.platform.aws.audit_lock import AuditLockVersionError, locks_table
from src.platform.aws.run_registry import set_run_pipeline_metadata, update_run_status
from src.platform.aws.ssm import get_github_token
from src.platform.github.client import GitHubClient, PullRequestState, comment_url
from src.platform.github.command_audit import update_command_audit_status
from src.platform.github.command_comment_cleanup import (
    delete_acknowledged_command_comment,
    delete_acknowledged_command_comments,
    delete_stale_confirm_token_comments,
)
from src.services.intent.confirm import confirm_intent
from src.services.intent.create import IntentCreationError, create_intent
from src.services.intent.registry import (
    delete_unused_intent,
    get_intent,
    store_intent_comment_metadata,
)

logger = get_logger(__name__)


class PullRequestNotOpenError(ValueError):
    """Raised when GitHub does not say that the pull request is open and not merged."""


_CONFIRM_PR_STATE_ERRORS = (
    PullRequestNotOpenError,
    requests.RequestException,
    ValueError,
)
_AUDIT_STATUS_ERRORS = (
    BotoCoreError,
    ClientError,
    LockHeldError,
    requests.RequestException,
    ValueError,
    AuditLockVersionError,
)


def _github_per_token_path() -> Callable[[str], tuple[str, GitHubClient]]:
    """Return a lookup from a token path to the token and its client.

    It reads each path once. A read that fails is not kept.
    """

    @cache
    def github(token_path: str) -> tuple[str, GitHubClient]:
        token = get_github_token(token_path)
        return token, GitHubClient(token)

    return github


@dataclass(frozen=True)
class _PullRequest:
    """The pull request of one handler call, with the GitHub access its steps share.

    The token is read on first use and is not kept for the next handler call.
    """

    repo: str
    number: int
    settings: dict[str, Any]
    github: Callable[[str], tuple[str, GitHubClient]] = field(
        default_factory=_github_per_token_path
    )

    @property
    def client(self) -> GitHubClient:
        _token, client = self.github(self.settings["ssm_openci_tf_github_token"])
        return client


def _post_comment(pull_request: _PullRequest, body: str) -> int:
    return pull_request.client.create_comment(
        pull_request.repo, pull_request.number, bound_comment(body)
    )


def _with_intent_command_context(
    webhook_info: dict[str, Any],
    action: str,
    body: str,
    *,
    comment_removed: bool = True,
    live_comment_suffix: str | None = None,
) -> str:
    repo = webhook_info.get("repo_name")
    pr_number = webhook_info.get("pr_number")
    comment_id = webhook_info.get("comment_id")
    comment_link = None
    if (
        isinstance(repo, str)
        and isinstance(pr_number, int)
        and isinstance(comment_id, int)
    ):
        comment_link = comment_url(repo, pr_number, comment_id)
    context = command_context_block(
        action=action,
        comment_body=webhook_info.get("comment_body")
        if isinstance(webhook_info.get("comment_body"), str)
        else None,
        comment_id=comment_id if isinstance(comment_id, int) else None,
        comment_link=comment_link,
        commit_hash=webhook_info.get("commit_hash")
        if isinstance(webhook_info.get("commit_hash"), str)
        else None,
        comment_removed=comment_removed,
        triggering_comment_live_suffix=live_comment_suffix,
    )
    return f"{context}\n\n---\n\n{body}"


def _delete_triggering_comment_after_replacement(
    pull_request: _PullRequest, comment_id: int | None
) -> None:
    warnings = delete_acknowledged_command_comment(
        pull_request.client, pull_request.repo, comment_id
    )
    for warning in warnings:
        logger.warning(warning)


def _delete_comments_after_replacement(
    pull_request: _PullRequest, comment_ids: list[int | None]
) -> None:
    warnings = delete_acknowledged_command_comments(
        pull_request.client, pull_request.repo, comment_ids
    )
    for warning in warnings:
        logger.warning(warning)


def _delete_stale_confirm_token_comments_after_replacement(
    pull_request: _PullRequest,
    confirm_token: str | None,
    *,
    exclude_comment_ids: set[int] | None = None,
) -> None:
    warnings = delete_stale_confirm_token_comments(
        pull_request.client,
        pull_request.repo,
        pull_request.number,
        confirm_token,
        exclude_comment_ids=exclude_comment_ids,
        should_delete_body=lambda body: body_is_confirm_intent_comment(
            body, str(confirm_token or "")
        ),
    )
    for warning in warnings:
        logger.warning(warning)


def _compensate_created_intent(
    pull_request: _PullRequest,
    token: str,
    *,
    intent_comment_id: int | None,
) -> None:
    try:
        if intent_comment_id is not None:
            _delete_comments_after_replacement(pull_request, [intent_comment_id])
        else:
            _delete_stale_confirm_token_comments_after_replacement(pull_request, token)
    finally:
        delete_unused_intent(token)


def _current_pr_state(pull_request: _PullRequest) -> PullRequestState:
    return pull_request.client.get_pr_state(pull_request.repo, pull_request.number)


def _current_pr_head_sha(pull_request: _PullRequest, require_open: bool = False) -> str:
    pr_state = _current_pr_state(pull_request)
    if require_open and (pr_state.state != "open" or pr_state.merged is not False):
        raise PullRequestNotOpenError("pull request is closed, merged, or unreadable")
    return pr_state.head_sha


def _mark_delivery_audit_not_supported(
    pull_request: _PullRequest, webhook: dict[str, Any]
) -> bool:
    delivery_id = webhook.get("delivery_id")
    if not isinstance(delivery_id, str):
        return False
    command_text = webhook.get("comment_body")
    audit_comment_id = update_command_audit_status(
        pull_request.client,
        pull_request.repo,
        pull_request.number,
        delivery_id=delivery_id,
        status="not supported",
        lock_table=locks_table(),
        command_text=command_text if isinstance(command_text, str) else "",
    )
    return isinstance(audit_comment_id, int)


def _closed_pr_intent_failure(
    event: dict[str, Any],
    webhook: dict[str, Any],
    settings: dict[str, Any],
    read_error: Exception,
    ignored: str,
) -> dict[str, Any]:
    """Refuse the command. Only a closed or merged pull request is reported as one."""
    # The token read of the caller may have failed, so this answer has its own client.
    pull_request = _PullRequest(webhook["repo_name"], webhook["pr_number"], settings)
    comment_id = webhook.get("comment_id")
    if isinstance(read_error, PullRequestNotOpenError):
        reason = f"pull request is not open; {ignored} ignored"
        comment_link = None
        if isinstance(comment_id, int):
            comment_link = comment_url(
                pull_request.repo, pull_request.number, comment_id
            )
        body = closed_pr_rejection_comment(
            comment_id=comment_id if isinstance(comment_id, int) else None,
            comment_link=comment_link,
            comment_body=webhook.get("comment_body")
            if isinstance(webhook.get("comment_body"), str)
            else None,
        )
    else:
        reason = f"GitHub could not be read; {ignored} ignored"
        action = str(event.get("action") or "")
        unreadable = IntentGateFailure(
            "openci-tf could not read this pull request from GitHub. "
            "Post the command again to retry."
        )
        body = _with_intent_command_context(
            webhook, action, intent_failure_comment(action, [unreadable])
        )
    try:
        audit_marked = _mark_delivery_audit_not_supported(pull_request, webhook)
    except _AUDIT_STATUS_ERRORS as error:
        logger.warning(
            "failed to mark delivery audit not supported for pr %s: %s",
            pull_request.number,
            error,
        )
        audit_marked = False
    if not audit_marked:
        _terminalize_intent_create_run(event, "failed")
        return {
            **event,
            "confirm_token": None,
            "intent_failed": True,
            "intent_failures": [reason, "unable to update command audit"],
        }
    if _post_comment(pull_request, body) is not None:
        _delete_comments_after_replacement(
            pull_request,
            [comment_id if isinstance(comment_id, int) else None],
        )
    _terminalize_intent_create_run(event, "failed")
    return {
        **event,
        "confirm_token": None,
        "intent_failed": True,
        "intent_failures": [reason],
    }


def _intent_is_not_ready(failures: list[IntentGateFailure]) -> bool:
    return any(failure.message.startswith("intent not ready") for failure in failures)


def _terminalize_intent_create_run(event: dict[str, Any], status: str) -> None:
    """Mark one intent-creation run terminal without indexing a pipeline apply step."""
    if status not in {"succeeded", "failed"}:
        raise ValueError(f"unsupported intent-create terminal status: {status}")
    run_id = event.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("intent-create run terminalization requires run_id")
    update_run_status(run_id, status)


def _record_confirmed_pipeline_metadata(
    event: dict[str, Any], confirmed: dict[str, Any]
) -> None:
    pipeline = confirmed.get("pipeline")
    if pipeline is None:
        return
    if not isinstance(pipeline, str) or not pipeline:
        raise ValueError("confirmed pipeline must be a non-empty string")
    step_count = confirmed.get("step_count")
    if type(step_count) is not int:
        raise ValueError("confirmed pipeline step_count must be an integer")
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return
    run_id = event.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("confirmed pipeline run requires run_id")
    set_run_pipeline_metadata(run_id, pipeline=pipeline, step_count=step_count)


def create_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    logger.info(
        "intent create handler invoked",
        extra={"run_id": event.get("run_id"), "action": event.get("action")},
    )
    action = str(event.get("action") or "")
    folders = event.get("folders") or []
    webhook = event["webhook_info"]
    settings = event["settings"]
    pr_number = webhook.get("pr_number")
    trigger_id = webhook.get("trigger_id")
    repo_name = webhook.get("repo_name")
    if (
        not isinstance(pr_number, int)
        or not isinstance(trigger_id, str)
        or not isinstance(repo_name, str)
    ):
        raise TypeError("intent creation requires pr_number, trigger_id, and repo_name")
    try:
        pull_request = _PullRequest(repo_name, pr_number, settings)
        commit_hash = _current_pr_head_sha(pull_request, require_open=True)
    except _CONFIRM_PR_STATE_ERRORS as error:
        logger.warning(
            "intent create ignored, pull request not open or not readable: %s",
            error,
            extra={"run_id": event.get("run_id"), "repo": repo_name, "action": action},
        )
        return _closed_pr_intent_failure(
            event,
            webhook,
            settings,
            error,
            "intent",
        )
    if not isinstance(folders, list) or not all(
        isinstance(folder, str) for folder in folders
    ):
        raise ValueError("folders must be a list of strings")
    requested_comment_id = webhook.get("comment_id")
    requested_comment_body = webhook.get("comment_body")
    if isinstance(requested_comment_body, str):
        requested_comment_body = normalized_command_context_line(requested_comment_body)
    try:
        failure, record = create_intent(
            action=action,
            folders=folders,
            trigger_id=trigger_id,
            pr_number=pr_number,
            commit_hash=commit_hash,
            pipeline=event.get("pipeline")
            if isinstance(event.get("pipeline"), str)
            else None,
            pipeline_step=event.get("pipeline_step")
            if isinstance(event.get("pipeline_step"), int)
            else None,
            requested_comment_id=requested_comment_id
            if isinstance(requested_comment_id, int)
            else None,
            requested_comment_body=requested_comment_body
            if isinstance(requested_comment_body, str)
            else None,
            github=pull_request.github,
        )
    except IntentCreationError as error:
        failures = [IntentGateFailure(str(error))]
        body = _with_intent_command_context(
            webhook, action, intent_failure_comment(action, failures)
        )
        if _post_comment(pull_request, body) is not None:
            _delete_triggering_comment_after_replacement(
                pull_request,
                requested_comment_id if isinstance(requested_comment_id, int) else None,
            )
        _terminalize_intent_create_run(event, "failed")
        return {
            **event,
            "intent_failed": True,
            "intent_failures": [failure.message for failure in failures],
        }
    if failure is not None or record is None:
        failures = (
            [failure]
            if failure is not None
            else [IntentGateFailure("intent gate failed")]
        )
        body = _with_intent_command_context(
            webhook, action, intent_failure_comment(action, failures)
        )
        if _post_comment(pull_request, body) is not None:
            _delete_triggering_comment_after_replacement(
                pull_request,
                requested_comment_id if isinstance(requested_comment_id, int) else None,
            )
        _terminalize_intent_create_run(event, "failed")
        return {
            **event,
            "intent_failed": True,
            "intent_failures": [item.message for item in failures],
        }
    summaries = [
        f"- `{folder}`: pinned plan from execution `{record['source_run_id']}`"
        for folder in record["folders"]
    ]
    body = intent_success_comment(
        IntentRecord(
            token=record["token"],
            trigger_id=record["trigger_id"],
            pr_number=record["pr_number"],
            action=record["action"],
            source_run_id=record["source_run_id"],
            folders=tuple(record["folders"]),
            commit_hash=record["commit_hash"],
            folder_pins=(),
            expires_at=record["expires_at"],
            pipeline=record.get("pipeline")
            if isinstance(record.get("pipeline"), str)
            else None,
            step_index=record.get("step_index")
            if isinstance(record.get("step_index"), int)
            else None,
            step_count=record.get("step_count")
            if isinstance(record.get("step_count"), int)
            else None,
            pipeline_sha256=record.get("pipeline_sha256")
            if isinstance(record.get("pipeline_sha256"), str)
            else None,
            intent_id=record.get("intent_id")
            if isinstance(record.get("intent_id"), str)
            else None,
        ),
        plan_summaries=summaries,
    )
    body = _with_intent_command_context(
        webhook,
        action,
        body,
        comment_removed=False,
        live_comment_suffix="cleanup deferred to terminal comment",
    )
    try:
        intent_comment_id = _post_comment(pull_request, body)
    except (BotoCoreError, ClientError, requests.RequestException):
        _compensate_created_intent(
            pull_request,
            record["token"],
            intent_comment_id=None,
        )
        raise
    if isinstance(intent_comment_id, int):
        try:
            store_intent_comment_metadata(
                record["token"],
                intent_comment_id=intent_comment_id,
            )
        except (IntentRegistryError, BotoCoreError, ClientError):
            _compensate_created_intent(
                pull_request,
                record["token"],
                intent_comment_id=intent_comment_id,
            )
            raise
        _terminalize_intent_create_run(event, "succeeded")
    # The user's request comment stays until the terminal apply/destroy
    # render deletes it (render/handler.py); only the intent comment replaces
    # it here.
    return {**event, "intent_created": True}


def confirm_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    logger.info(
        "intent confirm handler invoked",
        extra={"run_id": event.get("run_id"), "action": event.get("action")},
    )
    action = str(event.get("action") or "")
    token = str(event.get("confirm_token") or "")
    webhook = event["webhook_info"]
    settings = event["settings"]
    pr_number = webhook.get("pr_number")
    trigger_id = webhook.get("trigger_id")
    repo_name = webhook.get("repo_name")
    if (
        not isinstance(pr_number, int)
        or not isinstance(trigger_id, str)
        or not isinstance(repo_name, str)
    ):
        raise TypeError("confirm requires pr_number, trigger_id, and repo_name")
    try:
        pull_request = _PullRequest(repo_name, pr_number, settings)
        commit_hash = _current_pr_head_sha(pull_request, True)
    except _CONFIRM_PR_STATE_ERRORS as error:
        logger.warning(
            "intent confirm ignored, pull request not open or not readable: %s",
            error,
            extra={"run_id": event.get("run_id"), "repo": repo_name, "action": action},
        )
        return _closed_pr_intent_failure(
            event,
            webhook,
            settings,
            error,
            "confirmation",
        )
    failures, confirmed = confirm_intent(
        settings=settings,
        token=token,
        action=action,
        commit_hash=commit_hash,
        trigger_id=trigger_id,
        pr_number=pr_number,
        repo_name=repo_name,
        github=pull_request.github,
    )
    if failures or confirmed is None:
        body = _with_intent_command_context(
            webhook,
            action,
            intent_failure_comment(
                action, failures or [IntentGateFailure("confirmation failed")]
            ),
        )
        confirmation_comment_id = (
            webhook.get("comment_id")
            if isinstance(webhook.get("comment_id"), int)
            else None
        )
        if _post_comment(pull_request, body) is not None:
            related_ids: list[int | None] = [confirmation_comment_id]
            if not _intent_is_not_ready(failures):
                record = get_intent(token)
                record_matches_current_request = (
                    record is not None
                    and intent_record_matches_current_request(
                        record,
                        trigger_id=trigger_id,
                        pr_number=pr_number,
                        action=action,
                    )
                )
                if record_matches_current_request and record is not None:
                    related_ids.extend(
                        [record.intent_comment_id, record.requested_comment_id]
                    )
                _delete_comments_after_replacement(pull_request, related_ids)
                if record is None or record_matches_current_request:
                    _delete_stale_confirm_token_comments_after_replacement(
                        pull_request,
                        token,
                        exclude_comment_ids={
                            comment_id
                            for comment_id in related_ids
                            if isinstance(comment_id, int)
                        },
                    )
            else:
                _delete_comments_after_replacement(pull_request, related_ids)
        return {
            **event,
            "confirm_token": None,
            "intent_failed": True,
            "intent_failures": [item.message for item in failures],
        }
    _record_confirmed_pipeline_metadata(event, confirmed)
    # The request, intent, and confirmation comments stay until the terminal
    # apply/destroy comment exists; the render handler deletes them then.
    webhook_updates: dict[str, Any] = {"commit_hash": commit_hash}
    if isinstance(confirmed.get("pipeline"), str):
        webhook_updates["pipeline"] = confirmed["pipeline"]
    if isinstance(confirmed.get("step_index"), int):
        webhook_updates["pipeline_step_index"] = confirmed["step_index"]
    if isinstance(confirmed.get("step_count"), int):
        webhook_updates["pipeline_step_count"] = confirmed["step_count"]
    if isinstance(confirmed.get("pipeline_sha256"), str):
        webhook_updates["pipeline_sha256"] = confirmed["pipeline_sha256"]
    return {
        **event,
        "action": confirmed["action"],
        "folders": confirmed["folders"],
        # Confirmation must execute exactly the folder set stored in the intent.
        # The confirm command itself has no folders, so parse-time selection flags
        # describe the PR diff rather than the pinned intent and must not win.
        "all_flag": False,
        "affected_flag": False,
        "folder_pins": confirmed["folder_pins"],
        "source_plan_run_id": confirmed["source_plan_run_id"],
        "commit_hash": commit_hash,
        "webhook_info": {**webhook, **webhook_updates},
        "confirm_token": None,
        "consumed_confirm_token": token,
        "intent_confirmed": True,
        "requested_comment_id": confirmed.get("requested_comment_id"),
        "requested_comment_body": confirmed.get("requested_comment_body"),
        "intent_comment_id": confirmed.get("intent_comment_id"),
    }
