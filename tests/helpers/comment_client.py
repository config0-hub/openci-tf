# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The comments of one pull request, for tests that replace ``GitHubClient`` itself.

Prefer ``FakeGitHub``, which keeps the real client code. This is for tests of one call.
"""
from __future__ import annotations


class CommentClient:
    """Every stored comment belongs to the bot."""

    def __init__(self, comments: dict[int, str] | None = None) -> None:
        self.comments = dict(comments or {})
        self.posted: list[str] = []
        self.updated: list[tuple[int, str]] = []
        self.deleted: list[int] = []

    def token_login(self) -> str:
        return "openci-bot"

    def owns_comment(self, _repo: str, comment_id: int) -> bool:
        return comment_id in self.comments

    def get_comment_body(self, _repo: str, comment_id: int) -> str | None:
        return self.comments.get(comment_id)

    def find_comments_by_body_substring(self, _repo: str, _pr: int, needle: str) -> list[tuple[int, str]]:
        return [(number, self.token_login()) for number, body in self.comments.items() if needle in body]

    def create_comment(self, _repo: str, _pr: int, body: str) -> int:
        number = max([1000, *self.comments]) + 1
        self.comments[number] = body
        self.posted.append(body)
        return number

    def update_comment(self, _repo: str, comment_id: int, body: str) -> None:
        self.comments[comment_id] = body
        self.updated.append((comment_id, body))

    def delete_comment(self, _repo: str, comment_id: int) -> None:
        self.comments.pop(comment_id, None)
        self.deleted.append(comment_id)
