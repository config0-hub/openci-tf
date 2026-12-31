# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Delete acknowledged raw openci-tf user command comments by explicit comment id."""

from __future__ import annotations

from collections.abc import Callable

import requests

from src.platform.github.client import GitHubClient, find_bot_comments


def delete_acknowledged_command_comment(
    client: GitHubClient,
    repo: str,
    comment_id: int | None,
) -> None:
    """Delete one user command comment after a bot replacement comment is posted."""
    if not isinstance(comment_id, int):
        return
    try:
        client.delete_comment(repo, comment_id)
    except requests.HTTPError as error:
        if error.response is not None and error.response.status_code == 404:
            return
        raise


def own_comment_id(client: GitHubClient, repo: str, comment_id: object) -> int | None:
    """Return a stored bot comment id only while the current token's owner wrote it."""
    if isinstance(comment_id, int) and client.owns_comment(repo, comment_id):
        return comment_id
    return None


def delete_acknowledged_command_comments(
    client: GitHubClient,
    repo: str,
    comment_ids: list[int | None],
) -> None:
    """Delete multiple acknowledged command comments; raises on non-404 failures."""
    seen: set[int] = set()
    for comment_id in comment_ids:
        if not isinstance(comment_id, int) or comment_id in seen:
            continue
        seen.add(comment_id)
        delete_acknowledged_command_comment(client, repo, comment_id)


def delete_stale_confirm_token_comments(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    token: str | None,
    *,
    exclude_comment_ids: set[int] | None = None,
    should_delete_body: Callable[[str], bool] | None = None,
) -> None:
    """Delete structurally identified intent comments for a one-time token.

    A bot-authored result, audit, or terminal comment is not deleted merely
    because it contains ``confirm <token>`` in rendered output. Non-404 deletion
    failures raise.
    """
    if not isinstance(token, str) or not token.strip():
        return
    if should_delete_body is None:
        raise ValueError("stale confirm token cleanup requires a structural body predicate")
    excluded = exclude_comment_ids or set()
    needle = f"confirm {token.strip()}"
    for comment in find_bot_comments(client, repo, pr_number, (needle, should_delete_body)):
        if comment["id"] in excluded:
            continue
        delete_acknowledged_command_comment(client, repo, comment["id"])


def defer_command_comment_cleanup(action: str) -> bool:
    """Apply/destroy user commands are removed only after the terminal mutation comment."""
    return action in {"apply", "destroy"}
