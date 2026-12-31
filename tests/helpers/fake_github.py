# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An in-memory GitHub behind ``requests``, for tests that keep the real client code.

It answers the endpoints openci-tf calls for one repository and one pull request, checks
who is calling, and signs comments with the login of the caller, as GitHub does.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests

REPO = "org/repo"
PR_NUMBER = 7
HEAD_SHA = "a" * 40


def http_response(status: int, payload: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.url = "https://api.github.com"
    return response


class FakeGitHub:
    """Answer as GitHub would for a personal access token or for installation tokens."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, pat: str | None = None) -> None:
        self.logins: dict[str, str] = {pat: "pat-owner"} if pat else {}
        self.installation_tokens: set[str] = set()
        self.permissions = {"alice": "write"}
        self.pull: dict[str, Any] = {
            "number": PR_NUMBER,
            "state": "open",
            "merged": False,
            "head": {"sha": HEAD_SHA, "repo": {"full_name": REPO}},
            "base": {"repo": {"full_name": REPO}},
        }
        self.changed_files: list[dict[str, str]] = []
        self.comments: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, str]] = []
        self._last_comment = 1000
        github = self

        def request(_session: requests.Session, method: str, url: str, **kwargs: Any) -> requests.Response:
            headers = {**_session.headers, **(kwargs.get("headers") or {})}
            return github.answer(method.upper(), url, str(headers.get("Authorization", "")), kwargs)

        monkeypatch.setattr(requests.Session, "request", request)

    def add_comment(self, login: str, body: str) -> int:
        self._last_comment += 1
        self.comments[self._last_comment] = {
            "id": self._last_comment,
            "user": {"login": login},
            "body": body,
            "created_at": "2026-12-30T00:00:00Z",
        }
        return self._last_comment

    def bodies(self, login: str) -> list[str]:
        return [comment["body"] for comment in self.comments.values() if comment["user"]["login"] == login]

    def answer(self, method: str, url: str, authorization: str, kwargs: dict[str, Any]) -> requests.Response:
        path = urlsplit(url).path
        scheme, _, credential = authorization.partition(" ")
        self.calls.append((method, path, credential))
        app_answer = self.answer_app(method, path, scheme, credential, kwargs)
        if app_answer is not None:
            return app_answer
        login = self.logins.get(credential)
        if login is None:
            return http_response(401, {"message": "Bad credentials"})
        if path == "/user":
            if credential in self.installation_tokens:
                return http_response(403, {"message": "Resource not accessible by integration"})
            return http_response(200, {"login": login})
        if not path.startswith(f"/repos/{REPO}"):
            return http_response(404, {"message": "Not Found"})
        rest = path.removeprefix(f"/repos/{REPO}")
        if match := re.fullmatch(r"/collaborators/([^/]+)/permission", rest):
            if match[1] not in self.permissions:
                return http_response(404, {"message": "Not Found"})
            return http_response(200, {"permission": self.permissions[match[1]]})
        if rest == f"/pulls/{PR_NUMBER}":
            return http_response(200, self.pull)
        if rest == f"/pulls/{PR_NUMBER}/files":
            return http_response(200, self.changed_files)
        if rest == f"/issues/{PR_NUMBER}/comments":
            if method == "GET":
                return http_response(200, list(self.comments.values()))
            return http_response(201, {"id": self.add_comment(login, kwargs["json"]["body"])})
        if match := re.fullmatch(r"/issues/comments/(\d+)", rest):
            comment = self.comments.get(int(match[1]))
            if comment is None:
                return http_response(404, {"message": "Not Found"})
            if method == "DELETE":
                del self.comments[int(match[1])]
                return http_response(204, None)
            if method == "PATCH":
                comment["body"] = kwargs["json"]["body"]
            return http_response(200, comment)
        if rest in {"", "/contents", "/pulls", "/issues/comments"}:
            return http_response(200, [])
        raise AssertionError(f"unexpected GitHub call: {method} {path}")

    def answer_app(
        self, _method: str, _path: str, _scheme: str, _credential: str, _kwargs: dict[str, Any]
    ) -> requests.Response | None:
        """App endpoints. A plain GitHub user has none."""
        return None
