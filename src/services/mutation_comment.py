# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The one pull request comment of an apply or destroy run.

The confirmation prompt becomes the progress of the run and then its result. Each later step
finds the comment again, by its stored id or by the run that its hidden last line names.
"""

from __future__ import annotations

from dataclasses import dataclass

import requests

from src.domain.formatters.comment_bounds import bound_comment
from src.domain.github.comment_object_id import (
    body_is_confirm_intent_comment,
    find_mutation_run_marker,
    format_mutation_run_marker,
    mutation_run_marker_text,
)
from src.platform.github.client import GitHubClient, find_bot_comments

# The comment is gone, or the current credential may not edit it. Then a new one takes its place.
_NOT_EDITABLE = frozenset({403, 404, 410})
_STOPPED_AFTER_RESULT = (
    "> [!WARNING]\n"
    "> **openci-tf stopped after it posted this result.** The result above is what the run reported. "
    "The record of the run may be incomplete, so check it before the next apply or destroy."
)


def _edit(client: GitHubClient, repo: str, comment_id: int, body: str) -> bool:
    try:
        client.update_comment(repo, comment_id, body)
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code not in _NOT_EDITABLE:
            raise
        return False
    return True


def _own_body(client: GitHubClient, repo: str, comment_id: int | None) -> str | None:
    """Return the text of a stored comment that the current credential wrote."""
    if type(comment_id) is not int or comment_id < 1 or not client.owns_comment(repo, comment_id):
        return None
    return client.get_comment_body(repo, comment_id)


@dataclass(frozen=True)
class MutationComment:
    """``prompt_id`` is the stored id of the confirmation prompt that started this run."""

    client: GitHubClient
    repo: str
    pr_number: int
    run_id: str
    prompt_id: int | None = None

    def _names_this_run(self, body: str) -> bool:
        marker = find_mutation_run_marker(body)
        return marker is not None and marker["run_id"] == self.run_id

    def _current(self, *, ending: bool = False) -> tuple[int, str] | None:
        """Return the comment that the run shows now.

        The prompt can name this run and still not be it. When an edit of the prompt is refused, a newer
        comment takes its place, and the prompt keeps its old text. So the comments are always listed. When
        GitHub does not list them, the end of the run still goes to a prompt that names it. Progress does
        not, because it could repeat what a newer comment shows.
        """
        prompt = _own_body(self.client, self.repo, self.prompt_id)
        rule = (mutation_run_marker_text(self.run_id), self._names_this_run)
        named = {self.prompt_id: prompt} if prompt is not None and self.prompt_id and self._names_this_run(prompt) else {}
        try:
            listed = find_bot_comments(self.client, self.repo, self.pr_number, rule)
        except requests.RequestException:
            if not ending or not named:
                raise
            listed = []
        found = {item["id"]: item["body"] for item in listed} | named
        if found:
            # A result always wins over progress. Otherwise the newest comment is the live one.
            return max(found.items(), key=lambda item: (_has_result(item[1]), item[0]))
        if prompt is None or not self.prompt_id or find_mutation_run_marker(prompt):
            return None
        return self.prompt_id, prompt

    def _publish(self, current: tuple[int, str] | None, body: str, *, finished: bool) -> int:
        marker = format_mutation_run_marker(self.run_id, finished=finished)
        bounded = bound_comment(body, suffix=f"\n\n{marker}")
        if current and _edit(self.client, self.repo, current[0], bounded):
            return current[0]
        return self.client.create_comment(self.repo, self.pr_number, bounded)

    def show_progress(self, body: str) -> int:
        """Show a step of the run. A late or repeated step never replaces a result."""
        current = self._current()
        if current and _has_result(current[1]):
            return current[0]
        return self._publish(current, body, finished=False)

    def show_result(self, body: str) -> int:
        """Show how the run ended. A repeated call gives the same one comment."""
        return self._publish(self._current(ending=True), body, finished=True)

    def show_stop(self, body: str) -> int:
        """Show that the run stopped early. A result that is already there stays, with a warning."""
        current = self._current(ending=True)
        if current is None or not _has_result(current[1]):
            return self._publish(current, body, finished=True)
        if _STOPPED_AFTER_RESULT in current[1]:
            return current[0]
        kept = current[1].rstrip().rsplit("\n", 1)[0].rstrip()
        warning = f"\n\n{_STOPPED_AFTER_RESULT}"
        marker = format_mutation_run_marker(self.run_id, finished=True)
        bounded = bound_comment(kept, suffix=f"{warning}\n\n{marker}")
        if _edit(self.client, self.repo, current[0], bounded):
            return current[0]
        return self.client.create_comment(self.repo, self.pr_number, bounded)


def _has_result(body: str) -> bool:
    marker = find_mutation_run_marker(body)
    return marker is not None and marker["state"] == "result"


def refuse_in_prompt(
    client: GitHubClient, repo: str, comment_id: int | None, token: str, body: str
) -> bool:
    """Turn an open prompt into its refusal. A comment that a run already uses is left alone."""
    prompt = _own_body(client, repo, comment_id)
    if prompt is None or type(comment_id) is not int or not body_is_confirm_intent_comment(prompt, token):
        return False
    return _edit(client, repo, comment_id, bound_comment(body))
