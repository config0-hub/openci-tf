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
    plan_destroy_count,
)
from src.domain.formatters.command_text import normalized_command_context_line
from src.domain.formatters.intent import intent_failure_comment, intent_plan_summary, intent_success_comment
from src.domain.formatters.unmerged_apply import UnmergedApplyFinding, unmerged_apply_warning
from src.domain.github.comment_object_id import body_is_confirm_intent_comment
from src.domain.intent.models import (
    IntentGateFailure,
    intent_record_matches_current_request,
)
from src.domain.intent.plan_lookup import pinned_plan_output
from src.platform.aws.intent_registry import IntentRegistryError
from src.platform.aws.audit_lock import AuditLockVersionError, locks_table
from src.platform.aws.run_registry import set_run_pipeline_metadata, set_run_requester, update_run_status
from src.platform.aws.ssm import get_github_token
from src.platform.github.client import GitHubClient, PullRequestState, comment_url
from src.platform.github.command_audit import update_command_audit_status
from src.platform.github.command_comment_cleanup import (
    delete_acknowledged_command_comment,
    delete_acknowledged_command_comments,
    delete_stale_confirm_token_comments,
    own_comment_id,
)
from src.services.intent.confirm import confirm_intent
from src.services.intent.create import IntentCreationError, create_intent
from src.services.intent.registry import (
    delete_unused_intent,
    get_intent,
    intent_from_dict,
    store_intent_comment_metadata,
)
from src.services.unmerged_apply import UnmergedApplyLookup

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
    delete_acknowledged_command_comment(
        pull_request.client, pull_request.repo, comment_id
    )


def _delete_comments_after_replacement(
    pull_request: _PullRequest, comment_ids: list[int | None]
) -> None:
    delete_acknowledged_command_comments(
        pull_request.client, pull_request.repo, comment_ids
    )


def _delete_stale_confirm_token_comments_after_replacement(
    pull_request: _PullRequest,
    confirm_token: str | None,
    *,
    exclude_comment_ids: set[int] | None = None,
) -> None:
    delete_stale_confirm_token_comments(
        pull_request.client,
        pull_request.repo,
        pull_request.number,
        confirm_token,
        exclude_comment_ids=exclude_comment_ids,
        should_delete_body=lambda body: body_is_confirm_intent_comment(
            body, str(confirm_token or "")
        ),
    )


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


def _record_requester(event: dict[str, Any], login: str) -> None:
    """Name the requester on the run. The token is used, so a failure here must not stop the change."""
    run_id = event.get("run_id")
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME") or not isinstance(run_id, str) or not run_id:
        return
    try:
        set_run_requester(run_id, login)
    except (BotoCoreError, ClientError) as error:
        logger.warning("requester not recorded: %s", type(error).__name__, extra={"run_id": run_id})


def create_handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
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
        ingress_head = webhook.get("commit_hash")
        if isinstance(ingress_head, str) and ingress_head.lower() != commit_hash.lower():
            raise IntentCreationError("PR moved since the request — re-plan at the current head")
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
            requested_by=webhook.get("requested_by"),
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
    intent = intent_from_dict(record)
    summaries = []
    findings = []
    lookup = UnmergedApplyLookup(
        trigger_id=trigger_id,
        repo_name=repo_name,
        pr_number=pr_number,
        read_token=lambda: pull_request.github(settings["ssm_openci_tf_github_token"])[0],
    )
    for pin in intent.folder_pins:
        try:
            output = pinned_plan_output(
                pin=pin, repo_name=repo_name, pr_number=pr_number,
                action=action, commit_hash=intent.commit_hash,
            )
        except (BotoCoreError, ClientError, RuntimeError):
            output = ""
        state_location = record["state_locations"][pin.folder]
        summaries.append(intent_plan_summary(pin, state_location, output))
        earlier = lookup.for_state(state_location)
        if earlier is not None:
            findings.append(UnmergedApplyFinding(pin.folder, earlier, plan_destroy_count(output)))
    body = intent_success_comment(
        intent, plan_summaries=summaries, warning=unmerged_apply_warning(repo_name, findings, action)
    )
    body = _with_intent_command_context(
        {**webhook, "commit_hash": record["commit_hash"]},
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
                        [
                            own_comment_id(pull_request.client, repo_name, record.intent_comment_id),
                            record.requested_comment_id,
                        ]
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
    if isinstance(confirmed.get("requested_by"), str):
        webhook_updates["requested_by"] = confirmed["requested_by"]
        _record_requester(event, confirmed["requested_by"])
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
