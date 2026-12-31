# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fail-closed GitHub webhook entrypoint."""
from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from botocore.exceptions import BotoCoreError, ClientError

from src.core.errors import LockHeldError
from src.core.logging import get_logger
from src.core.models import Command, WebhookInfo
from src.domain.authorization import can_trigger
from src.domain.command.grammar import ParseError, parse_command
from src.domain.engine.invocation_id import (
    InvalidInvocationIdentityError,
    extract_delivery_id,
)
from src.domain.formatters.artifacts import (
    _redact_confirm_token,
    closed_pr_rejection_comment,
)
from src.domain.formatters.command_audit import unsupported_command_help_comment
from src.domain.github.comment_object_id import (
    body_has_trailing_hidden_marker,
    classify_comment_body,
)
from src.domain.run.request import RunRequest, RunRequestValidationError
from src.platform.aws.audit_lock import AuditLockVersionError, locks_table
from src.platform.aws.dynamo import get_repo_settings
from src.platform.aws.ssm import get_github_token
from src.platform.github.app_auth import GitHubAppCredentialError
from src.platform.github.client import (
    GitHubClient,
    comment_url,
    find_bot_comments,
    get_collaborator_permission,
    get_pull_request,
)
from src.platform.github.command_audit import record_command_audit, update_command_audit_status
from src.platform.github.command_comment_cleanup import (
    defer_command_comment_cleanup,
    delete_acknowledged_command_comment,
)
from src.services.orchestration.start_run import (
    OrchestrationError,
    start_run_from_request,
)
from src.services.webhook.parse_event import (
    extract_normalized_event,
    parse_github_event,
)
from src.services.webhook.run_request import github_run_request
from src.services.webhook.validate import verify_signature

logger = get_logger(__name__)

_UNSUPPORTED_REJECTION_SLEEP_SECONDS = 10
_TRANSIENT_HELP_MARKER_PREFIX = "<!-- openci-tf:transient-help delivery:"
_CLOSED_PR_IGNORE_MARKER_PREFIX = "<!-- openci-tf:closed-pr-ignore delivery:"
_MARKER_SUFFIX = " -->"
# Failures that make an audit row or acknowledgement comment impossible.
_ACKNOWLEDGEMENT_ERRORS = (
    requests.RequestException,
    LockHeldError,
    BotoCoreError,
    ClientError,
    ValueError,
    AuditLockVersionError,
)
_SAFE_ACTIONS = frozenset({"plan", "report", "plan_destroy", "drift"})


def _response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body)}


def _has_actionable_command(info: Any) -> bool:
    return bool((info.comment_body or "").strip())


def _parse_issue_comment(info: Any) -> Command:
    return parse_command(info.comment_body or "")


def _starts_with_tf_command(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    first = stripped.split()[0]
    return first.lower() == "tf"


def _delivery_marker(prefix: str, delivery_id: str) -> str:
    return f"{prefix}{delivery_id}{_MARKER_SUFFIX}"


def _with_delivery_marker(body: str, marker: str) -> str:
    return f"{body}\n\n{marker}"


def _bot_comments_with_marker(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    marker: str,
) -> list[int]:
    return [
        comment["id"]
        for comment in find_bot_comments(
            client,
            repo,
            pr_number,
            (marker, lambda body: body_has_trailing_hidden_marker(body, marker)),
        )
    ]


def _delete_bot_comments_with_marker(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    marker: str,
) -> None:
    for comment_id in _bot_comments_with_marker(client, repo, pr_number, marker):
        delete_acknowledged_command_comment(client, repo, comment_id)


def _parse_github_timestamp(value: str) -> datetime:
    if not value:
        raise ValueError("GitHub comment search returned no created_at")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _is_later(value: str | None, than: str | None) -> bool:
    """Compare two GitHub timestamps. A missing one proves nothing."""
    return bool(value and than) and _parse_github_timestamp(str(value)) > _parse_github_timestamp(str(than))


def _is_transient_help(body: str) -> bool:
    classification = classify_comment_body(body)
    return classification is not None and classification.kind == "transient-help"


def _delete_expired_transient_help_comments(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    *,
    now: datetime | None = None,
) -> None:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(
        seconds=_UNSUPPORTED_REJECTION_SLEEP_SECONDS
    )
    for comment in find_bot_comments(
        client, repo, pr_number, (_TRANSIENT_HELP_MARKER_PREFIX, _is_transient_help)
    ):
        if _parse_github_timestamp(str(comment.get("created_at") or "")) <= cutoff:
            delete_acknowledged_command_comment(client, repo, comment["id"])


def _record_audit_and_maybe_delete_command(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    comment_id: int | None,
    comment_body: str,
    status: str,
    *,
    delivery_id: str,
    delete_comment: bool,
) -> None:
    record_command_audit(
        client,
        repo,
        pr_number,
        command_text=comment_body,
        status=status,
        delivery_id=delivery_id,
        lock_table=locks_table(),
    )
    if delete_comment:
        delete_acknowledged_command_comment(client, repo, comment_id)


def _handle_unsupported_tf_command(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    comment_id: int | None,
    comment_body: str,
    delivery_id: str,
    reason: str | None = None,
) -> None:
    marker = _delivery_marker(_TRANSIENT_HELP_MARKER_PREFIX, delivery_id)
    _delete_bot_comments_with_marker(client, repo, pr_number, marker)
    record_command_audit(
        client,
        repo,
        pr_number,
        command_text=comment_body,
        status="not supported",
        delivery_id=delivery_id,
        lock_table=locks_table(),
    )
    rejection_id = client.create_comment(
        repo,
        pr_number,
        _with_delivery_marker(unsupported_command_help_comment(reason), marker),
    )
    time.sleep(_UNSUPPORTED_REJECTION_SLEEP_SECONDS)
    delete_acknowledged_command_comment(client, repo, rejection_id)
    delete_acknowledged_command_comment(client, repo, comment_id)


def _post_or_reuse_command_rejection_and_cleanup(
    *,
    client: GitHubClient,
    repo: str,
    pr_number: int,
    comment_id: int | None,
    body: str,
    delivery_id: str,
) -> None:
    marker = _delivery_marker(_CLOSED_PR_IGNORE_MARKER_PREFIX, delivery_id)
    matches = _bot_comments_with_marker(client, repo, pr_number, marker)
    for duplicate_comment_id in matches[1:]:
        delete_acknowledged_command_comment(client, repo, duplicate_comment_id)
    if not matches:
        client.create_comment(repo, pr_number, _with_delivery_marker(body, marker))
    delete_acknowledged_command_comment(client, repo, comment_id)


def _is_unreadable_pr_error(error: requests.RequestException) -> bool:
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return status in {403, 404}


def _pr_payload_is_open_unmerged(pr: dict[str, Any]) -> bool:
    raw_state = pr.get("state")
    state = str(raw_state) if raw_state else None
    merged = pr.get("merged")
    return state == "open" and merged is False


def _github_info_dict(info: Any) -> dict[str, Any]:
    comment_body = info.comment_body
    if isinstance(comment_body, str):
        comment_body = _redact_confirm_token(comment_body)
    return {
        "trigger_id": info.trigger_id,
        "commit_hash": info.commit_hash,
        "pr_number": info.pr_number,
        "comment_id": info.comment_id,
        "event_type": info.event_type,
        "username": info.username,
        "comment_body": comment_body,
    }


def _start_run(request: RunRequest, pr_number: int | None) -> dict[str, Any]:
    try:
        run_id, created = start_run_from_request(request)
    except OrchestrationError as error:
        logger.warning(
            "failed to start run for pr %s: %s",
            pr_number,
            error.__cause__ or error,
        )
        return _response(502, {"error": "Unable to start run"})
    return _response(200, {"message": "Accepted", "run_id": run_id, "created": created})


def _start_auto_plan(info: WebhookInfo, delivery_id: str) -> dict[str, Any]:
    """Plan the folders the PR changes. No command was posted, so none is audited or deleted."""
    try:
        request = github_run_request(
            _github_info_dict(info),
            action="plan",
            folders=[],
            all_flag=False,
            affected_flag=True,
            delivery_id=delivery_id,
        )
    except RunRequestValidationError as error:
        logger.warning("invalid automatic plan request for pr %s: %s", info.pr_number, error)
        return _response(422, {"error": "Invalid pull request event"})
    return _start_run(request, info.pr_number)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    norm = extract_normalized_event(event)
    if not norm.trigger_id:
        return _response(400, {"error": "Missing trigger_id"})
    body = base64.b64decode(norm.body) if norm.is_base64 else (norm.body.encode() if isinstance(norm.body, str) else norm.body)
    try:
        settings = get_repo_settings(norm.trigger_id)
    except ValueError:
        return _response(404, {"error": "Unknown trigger_id"})
    if norm.source == "api_gateway" and not verify_signature(body, norm.headers.get("x-hub-signature-256", ""), settings.secret):
        return _response(401, {"error": "Invalid signature"})
    try:
        payload = json.loads(body)
    except (TypeError, ValueError):
        return _response(400, {"error": "Invalid JSON"})
    info = parse_github_event(norm.headers.get("x-github-event", ""), payload, norm.trigger_id)
    if not info:
        return _response(200, {"message": "Event ignored"})
    if info.repo_name.casefold() != settings.repo_name.casefold():
        return _response(403, {"error": "Repository mismatch"})
    if info.event_type == "pull_request" and not settings.auto_plan:
        return _response(200, {"message": "Event ignored", "reason": "auto_plan_disabled"})
    if info.event_type == "pull_request" and not all(
        (info.pr_number, info.pr_api_url, info.commit_hash, info.head_repo_name, info.base_repo_name)
    ):
        # The run plans the commit that GitHub signed. Only a comment is pinned to the live head.
        return _response(422, {"error": "Missing pull request head"})
    pr_state: str | None = None
    pr_merged: bool | None = None
    pr_unreadable = False
    live_head: str | None = None
    live_updated_at: str | None = None
    try:
        token = get_github_token(settings.ssm_openci_tf_github_token)
        if info.pr_api_url:
            pr = get_pull_request(info.pr_api_url, token)
            raw_state = pr.get("state")
            pr_state = str(raw_state) if raw_state else None
            raw_merged = pr.get("merged")
            pr_merged = raw_merged if isinstance(raw_merged, bool) else None
            live_head = (pr.get("head") or {}).get("sha")
            live_updated_at = pr.get("updated_at")
            if not info.commit_hash or not info.head_repo_name:
                info.commit_hash = pr.get("head", {}).get("sha")
                info.head_repo_name = pr.get("head", {}).get("repo", {}).get("full_name")
                info.base_repo_name = pr.get("base", {}).get("repo", {}).get("full_name")
    except requests.RequestException as error:
        # A 403/404 on the PR itself is unreadable state for a tf command: it is
        # acknowledged like a closed PR below. Anything else stays a 502.
        if not _is_unreadable_pr_error(error) or info.event_type != "issue_comment" or not info.pr_number:
            logger.warning(
                "failed to read the pull request for pr %s: %s",
                info.pr_number,
                error,
            )
            return _response(502, {"error": "Unable to pin pull request head"})
        pr_unreadable = True
    except (BotoCoreError, ClientError, GitHubAppCredentialError) as error:
        logger.warning(
            "failed to read the GitHub token for pr %s: %s",
            info.pr_number,
            error,
        )
        return _response(502, {"error": "Unable to pin pull request head"})
    if info.pr_number and not pr_unreadable and (not info.commit_hash or not info.head_repo_name or not info.base_repo_name):
        return _response(422, {"error": "Missing pull request head"})
    head_repo = info.head_repo_name
    base_repo = info.base_repo_name
    if info.pr_number and head_repo is not None and base_repo is not None and head_repo.casefold() != base_repo.casefold():
        return _response(403, {"error": "Fork pull requests are refused"})
    try:
        permission = get_collaborator_permission(settings.repo_name, info.username, token)
    except requests.RequestException as error:
        logger.warning(
            "failed to read the actor permission for pr %s: %s",
            info.pr_number,
            error,
        )
        return _response(403, {"error": "Actor permission denied"})
    if not can_trigger(permission):
        return _response(403, {"error": "Actor permission denied"})
    try:
        delivery_id = extract_delivery_id(norm.headers)
    except InvalidInvocationIdentityError as error:
        return _response(400, {"error": str(error)})
    if delivery_id is None:
        return _response(400, {"error": "missing GitHub delivery id"})
    if info.event_type == "pull_request":
        if pr_state != "open" or pr_merged is not False:
            return _response(200, {"message": "Event ignored", "reason": "pull_request_not_open"})
        if live_head != info.commit_hash and _is_later(live_updated_at, info.pr_updated_at):
            # The head moved after this event, and that push has its own delivery. Without
            # proof that the read is newer, GitHub may not have caught up and no other
            # delivery will come, so the run starts and the resolver checks the head again.
            return _response(200, {"message": "Event ignored", "reason": "pull_request_head_changed"})
        return _start_auto_plan(info, delivery_id)
    if info.pr_number:
        client = GitHubClient(token)
        try:
            _delete_expired_transient_help_comments(
                client, settings.repo_name, info.pr_number
            )
        except _ACKNOWLEDGEMENT_ERRORS as error:
            logger.warning(
                "failed to clean stale unsupported-command comments for pr %s: %s",
                info.pr_number,
                error,
            )
            return _response(502, {"error": "Unable to acknowledge command"})
    if not _has_actionable_command(info):
        return _response(200, {"message": "Event ignored"})
    if (
        info.event_type == "issue_comment"
        and info.pr_number
        and (pr_unreadable or pr_state != "open" or pr_merged is not False)
    ):
        comment_link = (
            comment_url(settings.repo_name, info.pr_number, info.comment_id)
            if info.comment_id is not None
            else None
        )
        rejection_body = closed_pr_rejection_comment(
            comment_id=info.comment_id,
            comment_link=comment_link,
            comment_body=info.comment_body,
        )
        try:
            record_command_audit(
                client,
                settings.repo_name,
                info.pr_number,
                command_text=info.comment_body or "",
                status="not supported",
                delivery_id=delivery_id,
                lock_table=locks_table(),
            )
            _post_or_reuse_command_rejection_and_cleanup(
                client=client,
                repo=settings.repo_name,
                pr_number=info.pr_number,
                comment_id=info.comment_id,
                body=rejection_body,
                delivery_id=delivery_id,
            )
        except _ACKNOWLEDGEMENT_ERRORS as error:
            logger.warning(
                "failed to post closed-PR rejection comment for pr %s: %s",
                info.pr_number,
                error,
            )
            return _response(502, {"error": "Unable to acknowledge command"})
        return _response(
            200,
            {"message": "Event ignored", "reason": "pull_request_not_open"},
        )
    try:
        cmd = _parse_issue_comment(info)
    except ParseError as parse_error:
        if info.pr_number and _starts_with_tf_command(info.comment_body or ""):
            try:
                _handle_unsupported_tf_command(
                    reason=parse_error.public_reason,
                    client=client,
                    repo=settings.repo_name,
                    pr_number=info.pr_number,
                    comment_id=info.comment_id,
                    comment_body=info.comment_body or "",
                    delivery_id=delivery_id,
                )
            except _ACKNOWLEDGEMENT_ERRORS as error:
                logger.warning(
                    "failed to handle unsupported tf command for pr %s: %s",
                    info.pr_number,
                    error,
                )
                return _response(502, {"error": "Unable to acknowledge command"})
        return _response(
            200,
            {"message": "Event ignored", "reason": "invalid_command"},
        )
    action = cmd.effective_action
    folders = list(cmd.folders)
    all_flag = bool(cmd.all_flag)
    affected_flag = bool(cmd.affected_flag)
    if action not in _SAFE_ACTIONS and action not in {"apply", "destroy"}:
        return _response(200, {"message": "Unsafe action ignored"})
    try:
        if action in {"apply", "destroy"}:
            request = github_run_request(
                _github_info_dict(info),
                action=action,
                folders=list(cmd.folders),
                all_flag=False,
                affected_flag=False,
                delivery_id=delivery_id,
                confirm_token=cmd.confirm_token,
                intent_create=cmd.confirm_token is None,
                intent_confirm=cmd.confirm_token is not None,
                pipeline=cmd.pipeline,
                pipeline_step=cmd.pipeline_step,
            )
        else:
            request = github_run_request(
                _github_info_dict(info),
                action=action,
                folders=folders,
                all_flag=all_flag,
                affected_flag=affected_flag,
                delivery_id=delivery_id,
                pipeline=cmd.pipeline,
                pipeline_step=cmd.pipeline_step,
            )
    except RunRequestValidationError as error:
        if info.pr_number and _starts_with_tf_command(info.comment_body or ""):
            try:
                _handle_unsupported_tf_command(
                    client=client,
                    repo=settings.repo_name,
                    pr_number=info.pr_number,
                    comment_id=info.comment_id,
                    comment_body=info.comment_body or "",
                    delivery_id=delivery_id,
                )
            except _ACKNOWLEDGEMENT_ERRORS as acknowledgement_error:
                logger.warning(
                    "failed to handle invalid request for pr %s: %s",
                    info.pr_number,
                    acknowledgement_error,
                )
                return _response(502, {"error": "Unable to acknowledge command"})
        logger.warning(
            "invalid GitHub run request for pr %s: %s",
            info.pr_number,
            error,
        )
        return _response(
            200,
            {"message": "Event ignored", "reason": "invalid_command"},
        )
    if info.pr_number:
        delete_command_after_acceptance = not defer_command_comment_cleanup(cmd.action)
        try:
            _record_audit_and_maybe_delete_command(
                client,
                settings.repo_name,
                info.pr_number,
                info.comment_id,
                info.comment_body or "",
                "accepted",
                delivery_id=delivery_id,
                delete_comment=False,
            )
        except _ACKNOWLEDGEMENT_ERRORS as error:
            logger.warning(
                "failed to record accepted command audit for pr %s: %s",
                info.pr_number,
                error,
            )
            return _response(502, {"error": "Unable to record command audit"})
        try:
            latest_pr = get_pull_request(info.pr_api_url, token) if info.pr_api_url else {}
            latest_pr_open = _pr_payload_is_open_unmerged(latest_pr)
        except requests.RequestException as error:
            if not _is_unreadable_pr_error(error):
                logger.warning(
                    "failed to read the pull request again after the audit for pr %s: %s",
                    info.pr_number,
                    error,
                )
                return _response(502, {"error": "Unable to pin pull request head"})
            latest_pr_open = False
        if not latest_pr_open:
            comment_link = (
                comment_url(settings.repo_name, info.pr_number, info.comment_id)
                if info.comment_id is not None
                else None
            )
            rejection_body = closed_pr_rejection_comment(
                comment_id=info.comment_id,
                comment_link=comment_link,
                comment_body=info.comment_body,
            )
            try:
                audit_comment_id = update_command_audit_status(
                    client,
                    settings.repo_name,
                    info.pr_number,
                    delivery_id=delivery_id,
                    status="not supported",
                    lock_table=locks_table(),
                    command_text=info.comment_body or "",
                )
                if not isinstance(audit_comment_id, int):
                    raise ValueError("audit status update returned no comment id")
                _post_or_reuse_command_rejection_and_cleanup(
                    client=client,
                    repo=settings.repo_name,
                    pr_number=info.pr_number,
                    comment_id=info.comment_id,
                    body=rejection_body,
                    delivery_id=delivery_id,
                )
            except _ACKNOWLEDGEMENT_ERRORS as error:
                logger.warning(
                    "failed to post closed-PR rejection comment for pr %s: %s",
                    info.pr_number,
                    error,
                )
                return _response(502, {"error": "Unable to acknowledge command"})
            return _response(
                200,
                {"message": "Event ignored", "reason": "pull_request_not_open"},
            )
        if delete_command_after_acceptance:
            try:
                delete_acknowledged_command_comment(client, settings.repo_name, info.comment_id)
            except _ACKNOWLEDGEMENT_ERRORS as error:
                logger.warning(
                    "failed to delete accepted command comment for pr %s: %s",
                    info.pr_number,
                    error,
                )
                return _response(502, {"error": "Unable to record command audit"})
    return _start_run(request, info.pr_number)
