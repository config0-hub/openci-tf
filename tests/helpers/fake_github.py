# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""An in-memory GitHub behind ``requests``, for tests that keep the real client code.

It answers the endpoints openci-tf calls for one repository and one pull request, checks
who is calling, and signs comments with the login of the caller, as GitHub does.
"""
from __future__ import annotations

import base64
import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

REPO = "org/repo"
PR_NUMBER = 7
HEAD_SHA = "a" * 40
PULL_UPDATED_AT = "2026-12-30T00:00:10Z"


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
            "updated_at": PULL_UPDATED_AT,
            "head": {"sha": HEAD_SHA, "repo": {"full_name": REPO}},
            "base": {"repo": {"full_name": REPO}},
        }
        self.changed_files: list[dict[str, str]] = []
        self.comments: dict[int, dict[str, Any]] = {}
        self.hooks: list[dict[str, Any]] = []
        # Every accepted commit status, with the commit it was set on. GitHub shows the last of a context.
        self.statuses: list[dict[str, Any]] = []
        self.statuses_granted = True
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
                if comment["user"]["login"] != login:
                    return http_response(403, {"message": "Resource not accessible"})
                comment["body"] = kwargs["json"]["body"]
            return http_response(200, comment)
        if (method, rest) == ("POST", "/hooks"):
            if any(hook["config"]["url"] == kwargs["json"]["config"]["url"] for hook in self.hooks):
                return http_response(422, {"message": f"Hook already exists: {kwargs['json']}"})
            self.hooks.append(kwargs["json"])
            return http_response(201, {"id": 77, "config": {"secret": "********"}})
        if match := re.fullmatch(r"/statuses/([0-9a-f]{40})", rest):
            assert method == "POST"
            if not self.may_write_statuses(credential):
                return http_response(403, {"message": "Resource not accessible by personal access token"})
            self.statuses.append({"sha": match[1], **kwargs["json"]})
            return http_response(201, {"id": len(self.statuses)})
        if rest in {"", "/contents", "/pulls", "/issues/comments"}:
            return http_response(200, [])
        raise AssertionError(f"unexpected GitHub call: {method} {path}")

    def may_write_statuses(self, _credential: str) -> bool:
        return self.statuses_granted

    def answer_app(
        self, _method: str, _path: str, _scheme: str, _credential: str, _kwargs: dict[str, Any]
    ) -> requests.Response | None:
        """App endpoints. A plain GitHub user has none."""
        return None


class FakeGitHubApp(FakeGitHub):
    """GitHub for one installed App. It checks each JWT and issues a new token per request."""

    LOGIN = "my-openci[bot]"

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_key = self.key.private_bytes(
            Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()
        ).decode()
        self.credential = json.dumps(
            {"app_id": "123", "installation_id": "456", "repository": REPO, "private_key": self.private_key}
        )
        self.issued: list[str] = []
        self.token_requests: list[dict[str, Any]] = []
        self.suspended = False
        self._status_tokens: set[str] = set()

    def may_write_statuses(self, credential: str) -> bool:
        return credential in self._status_tokens

    def answer_app(
        self, method: str, path: str, scheme: str, credential: str, kwargs: dict[str, Any]
    ) -> requests.Response | None:
        if not path.startswith("/app"):
            return None
        assert scheme == "Bearer"
        self._check_jwt(credential)
        if (method, path) == ("GET", "/app"):
            return http_response(200, {"slug": "my-openci"})
        if (method, path) != ("POST", "/app/installations/456/access_tokens"):
            return http_response(404, {"message": "Not Found"})
        if self.suspended:
            return http_response(403, {"message": "This installation has been suspended"})
        self.token_requests.append(kwargs["json"])
        if "statuses" in kwargs["json"]["permissions"] and not self.statuses_granted:
            return http_response(422, {"message": "The permissions requested are not granted to this installation."})
        token = f"ghs_123_eyJhbGciOiJ.pay-load_{len(self.issued)}.{'s' * 40}"
        self.issued.append(token)
        self.installation_tokens.add(token)
        self.logins[token] = self.LOGIN
        if kwargs["json"]["permissions"].get("statuses") == "write":
            self._status_tokens.add(token)
        return http_response(201, {"token": token, "expires_at": "2026-12-30T01:00:00Z"})

    def _check_jwt(self, jwt: str) -> None:
        def decode(part: str) -> bytes:
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

        header, claims, signature = jwt.split(".")
        self.key.public_key().verify(
            decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), SHA256()
        )
        assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
        values = json.loads(decode(claims))
        assert values["iss"] == "123"
        assert values["iat"] <= time.time() < values["exp"]
        assert values["exp"] - values["iat"] <= 600
