# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub comment lifecycle helpers for render."""

from __future__ import annotations

from typing import Any, Callable, cast

import requests

from src.domain.formatters.artifacts import (
    bound_comment,
    ensure_trailing_status_comment_marker,
    metadata_section,
    prominent_command_header,
    status_comment_marker_prefix,
)
from src.domain.github.comment_object_id import (
    body_has_legacy_opaque_tag,
    body_has_status_comment_marker_prefix,
    body_has_trailing_managed_marker,
    comment_type_for_action,
    folder_value_for_comment,
    format_comment_object_marker,
    legacy_folder_suffix,
    legacy_opaque_tag,
    legacy_summary_suffix,
)
from src.platform.github.client import GitHubClient, comment_url, find_bot_comments
from src.platform.github.command_comment_cleanup import delete_acknowledged_command_comment


def _uses_github_pr(event: dict[str, Any]) -> bool:
    webhook = event["webhook_info"]
    notification = (
        event.get("notification_target") or webhook.get("notification_target") or {}
    )
    if isinstance(notification, dict) and notification.get("type") == "registry":
        return False
    return isinstance(webhook.get("pr_number"), int)


def _command_context_from_event(
    event: dict[str, Any],
    run_id: str | None = None,
    *,
    comments_removed: bool = False,
    account_id: str | None = None,
    source_plan_run_id: str | None = None,
    include_account: bool = True,
    include_source_plan_run_id: bool = True,
) -> str:
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return ""
    action = str(event.get("action") or webhook.get("action") or "plan")
    if action == "report":
        return ""
    folders = event.get("folders")
    folder_list = list(folders) if isinstance(folders, list) else []
    all_flag = bool(event.get("all_flag"))
    affected_flag = bool(event.get("affected_flag"))
    comment_id = webhook.get("comment_id")
    comment_link = None
    pr_number = webhook.get("pr_number")
    repo_name = webhook.get("repo_name")
    if isinstance(comment_id, int) and isinstance(pr_number, int) and isinstance(repo_name, str):
        comment_link = comment_url(repo_name, pr_number, comment_id)
    resolved_run_id = run_id
    if not resolved_run_id:
        raw_run_id = event.get("run_id")
        resolved_run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
    commit_hash = webhook.get("commit_hash")
    requested_comment_body = event.get("requested_comment_body")
    if action in {"apply", "destroy"} and isinstance(requested_comment_body, str):
        requested_comment_id = event.get("requested_comment_id")
        requested_link = None
        if (
            isinstance(requested_comment_id, int)
            and isinstance(pr_number, int)
            and isinstance(repo_name, str)
        ):
            requested_link = comment_url(repo_name, pr_number, requested_comment_id)
        confirmation_body = (
            webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None
        )
        return metadata_section(
            action=action,
            requested_comment_body=requested_comment_body,
            requested_comment_id=requested_comment_id if isinstance(requested_comment_id, int) else None,
            requested_comment_link=requested_link,
            confirmation_comment_body=confirmation_body,
            confirmation_comment_id=comment_id if isinstance(comment_id, int) else None,
            confirmation_comment_link=comment_link,
            run_id=resolved_run_id,
            commit_hash=commit_hash if isinstance(commit_hash, str) else None,
            comments_removed=comments_removed,
            account_id=account_id,
            source_plan_run_id=source_plan_run_id,
            include_account=include_account,
            include_source_plan_run_id=include_source_plan_run_id,
        )
    return metadata_section(
        action=action,
        folders=folder_list,
        all_flag=all_flag,
        affected_flag=affected_flag,
        comment_body=webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None,
        comment_id=comment_id if isinstance(comment_id, int) else None,
        comment_link=comment_link,
        run_id=resolved_run_id,
        commit_hash=commit_hash if isinstance(commit_hash, str) else None,
        comments_removed=comments_removed,
        pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
        pipeline_step=webhook.get("pipeline_step_index")
        if isinstance(webhook.get("pipeline_step_index"), int)
        else None,
        account_id=account_id,
        source_plan_run_id=source_plan_run_id,
        include_account=include_account,
        include_source_plan_run_id=include_source_plan_run_id,
    )


def _with_command_context(
    event: dict[str, Any],
    body: str,
    run_id: str | None = None,
    *,
    comments_removed: bool = False,
    account_id: str | None = None,
    source_plan_run_id: str | None = None,
    include_account: bool = True,
    include_source_plan_run_id: bool = True,
    include_metadata: bool = True,
) -> str:
    if not _uses_github_pr(event):
        return body
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return body
    action = str(event.get("action") or webhook.get("action") or "plan")
    if action == "report":
        return body
    folders = event.get("folders")
    folder_list = list(folders) if isinstance(folders, list) else []
    commit_hash = webhook.get("commit_hash")
    header = prominent_command_header(
        action=action,
        folders=folder_list,
        all_flag=bool(event.get("all_flag")),
        affected_flag=bool(event.get("affected_flag")),
        comment_body=webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None,
        pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
        pipeline_step=webhook.get("pipeline_step_index")
        if isinstance(webhook.get("pipeline_step_index"), int)
        else None,
        requested_comment_body=event.get("requested_comment_body")
        if isinstance(event.get("requested_comment_body"), str)
        else None,
        commit_hash=commit_hash if isinstance(commit_hash, str) else None,
    )
    parts = [header, body]
    if include_metadata:
        metadata = _command_context_from_event(
            event,
            run_id=run_id,
            comments_removed=comments_removed,
            account_id=account_id,
            source_plan_run_id=source_plan_run_id,
            include_account=include_account,
            include_source_plan_run_id=include_source_plan_run_id,
        )
        if metadata:
            parts.append(metadata)
    composed = "\n\n".join(parts)
    if run_id and status_comment_marker_prefix(run_id) in composed:
        composed = ensure_trailing_status_comment_marker(composed, run_id)
    return composed


def _bot_authored_comment_ids(
    client: GitHubClient,
    repo: str,
    pr: int,
    *rules: tuple[str, Callable[[str], bool]],
) -> list[int]:
    # Some test fakes only post and delete. There is no bot login to look for.
    if not callable(getattr(client, "token_login", None)):
        return []
    return [comment["id"] for comment in find_bot_comments(client, repo, pr, *rules)]


def _delete_and_repost_unmanaged(
    client: GitHubClient, repo: str, pr: int, body: str, suffix: str
) -> int:
    tag = legacy_opaque_tag(repo, pr, suffix)
    for comment_id in _bot_authored_comment_ids(
        client,
        repo,
        pr,
        (tag, lambda body: body_has_legacy_opaque_tag(body, tag)),
    ):
        client.delete_comment(repo, comment_id)
    return client.create_comment(repo, pr, bound_comment(body, suffix=f"\n\n#{tag}"))


def _managed_comment_marker(
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
) -> str:
    comment_type = comment_type_for_action(action, report_all=report_all)
    folder_value = folder_value_for_comment(
        comment_type, folder if not report_all else "all"
    )
    return format_comment_object_marker(repo, pr, comment_type, folder_value)


def _legacy_suffix_for_managed_comment(
    action: str, folder: str, *, report_all: bool = False
) -> str:
    if report_all:
        return legacy_summary_suffix()
    return legacy_folder_suffix(folder)


class _KeptComments:
    """The bot's comments of the PR, listed at the first lookup and kept for the render.

    Only for a folder whose lock this run holds. Another run can replace the comment of a
    skipped folder or the ``all`` summary at any time, so those need a fresh listing.
    """

    def __init__(self, client: GitHubClient) -> None:
        self._client = client
        self._comments: list[dict[str, Any]] | None = None

    def bot_comments(
        self, repo: str, pr: int, matches: Callable[[str], bool]
    ) -> list[dict[str, Any]]:
        """Answer the lookup of ``GitHubClient`` from the kept list."""
        if self._comments is None:
            self._comments = self._client.bot_comments(repo, pr, lambda _body: True)
        return [comment for comment in self._comments if matches(comment["body"])]

    def drop(self, comment_id: int) -> None:
        self._comments = [
            comment for comment in self._comments or [] if comment["id"] != comment_id
        ]


def _delete_managed_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    marker: str,
    *,
    legacy_suffix: str,
    kept: _KeptComments | None = None,
) -> None:
    legacy_tag = legacy_opaque_tag(repo, pr, legacy_suffix)
    rules = (
        (legacy_tag, lambda body: body_has_legacy_opaque_tag(body, legacy_tag)),
        (marker, lambda body: body_has_trailing_managed_marker(body, marker)),
    )
    # Some test fakes have no listing to keep.
    if kept is None or not callable(getattr(client, "bot_comments", None)):
        for comment_id in _bot_authored_comment_ids(client, repo, pr, *rules):
            client.delete_comment(repo, comment_id)
        return
    for comment in find_bot_comments(cast(GitHubClient, kept), repo, pr, *rules):
        # A kept id can be old: a 404 says that the comment is already gone.
        delete_acknowledged_command_comment(client, repo, comment["id"])
        kept.drop(comment["id"])


def _delete_and_repost(
    client: GitHubClient,
    repo: str,
    pr: int,
    body: str,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
    emit_marker: bool = True,
    kept: _KeptComments | None = None,
) -> int:
    marker = _managed_comment_marker(repo, pr, action, folder, report_all=report_all)
    _delete_managed_comment(
        client,
        repo,
        pr,
        marker,
        legacy_suffix=_legacy_suffix_for_managed_comment(
            action, folder, report_all=report_all
        ),
        kept=kept,
    )
    suffix = f"\n\n{marker}" if emit_marker else ""
    return client.create_comment(repo, pr, bound_comment(body, suffix=suffix))


def _upsert_managed_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    body: str,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
    existing_comment_id: int | None = None,
    emit_marker: bool = True,
) -> int:
    marker = _managed_comment_marker(repo, pr, action, folder, report_all=report_all)
    suffix = f"\n\n{marker}" if emit_marker else ""
    bounded = bound_comment(body, suffix=suffix)
    if isinstance(existing_comment_id, int) and existing_comment_id > 0:
        try:
            client.update_comment(repo, existing_comment_id, bounded)
            return existing_comment_id
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
    _delete_managed_comment(
        client,
        repo,
        pr,
        marker,
        legacy_suffix=_legacy_suffix_for_managed_comment(
            action, folder, report_all=report_all
        ),
    )
    return client.create_comment(repo, pr, bounded)


def _delete_generated_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
) -> None:
    marker = _managed_comment_marker(repo, pr, action, folder, report_all=report_all)
    _delete_managed_comment(
        client,
        repo,
        pr,
        marker,
        legacy_suffix=_legacy_suffix_for_managed_comment(
            action, folder, report_all=report_all
        ),
    )


def _delete_transient_status_comment(
    client: GitHubClient, repo: str, pr: int, run_id: str
) -> None:
    prefix = status_comment_marker_prefix(run_id)
    for comment_id in _bot_authored_comment_ids(
        client,
        repo,
        pr,
        (prefix, lambda body: body_has_status_comment_marker_prefix(body, prefix)),
    ):
        delete_acknowledged_command_comment(client, repo, comment_id)
