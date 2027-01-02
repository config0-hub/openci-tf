# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub API client for PR comment operations."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

GITHUB_API = "https://api.github.com"
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


class GitHubChangedFilesLimitExceeded(ValueError):
    """Raised when changed-file pagination exceeds a caller-provided cap."""


class GitHubCallError(requests.RequestException):
    """A GitHub call gave no usable answer. The text never holds a header or a request body.

    It carries no ``response``: callers read a 403 or 404 response as an unreadable pull
    request, and this failure says nothing about the pull request. ``status_code`` is
    None when GitHub did not answer.
    """

    def __init__(self, message: str, *, status_code: int | None = None, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


_GITHUB_OK_HTTP = frozenset({200, 201, 204})
_URLLIB3_TOO_MANY_STATUS = re.compile(r"too many (\d{3}) error")


def _http_status_code(response: requests.Response) -> int | None:
    status = getattr(response, "status_code", None)
    return status if type(status) is int else None


def _github_rate_limited(response: requests.Response) -> bool:
    status = _http_status_code(response)
    if status is None:
        return False
    return status == 429 or (
        status == 403
        and (
            "retry-after" in response.headers
            or response.headers.get("x-ratelimit-remaining") == "0"
        )
    )


def is_retryable_github_http(response: requests.Response) -> bool:
    """Say whether Step Functions should retry the render delivery task for this HTTP answer."""
    status = _http_status_code(response)
    if status is None:
        return False
    if status >= 500:
        return True
    return _github_rate_limited(response)


def github_call_error_for_response(purpose: str, response: requests.Response) -> GitHubCallError:
    return GitHubCallError(
        f"{purpose} failed: HTTP {response.status_code}",
        status_code=response.status_code,
        rate_limited=_github_rate_limited(response),
    )


def _github_transport_call_error(purpose: str, error: requests.RequestException) -> GitHubCallError:
    return GitHubCallError(f"{purpose} failed: {type(error).__name__}")


def _synthetic_response_for_status(status: int) -> requests.Response:
    wrapped = requests.Response()
    wrapped.status_code = status
    return wrapped


def _status_from_urllib3_retry_reason(reason: object) -> int | None:
    detail = getattr(reason, "reason", reason)
    match = _URLLIB3_TOO_MANY_STATUS.search(str(detail))
    if match is None:
        return None
    return int(match.group(1))


def _response_from_request_retry_failure(error: requests.RequestException) -> requests.Response | None:
    """Best-effort last HTTP answer when urllib3 exhausts retries."""
    response = getattr(error, "response", None)
    if response is not None:
        return response
    reason = error.args[0] if error.args else None
    if reason is None:
        return None
    pool_response = getattr(reason, "response", None)
    if pool_response is not None:
        status = getattr(pool_response, "status", None)
        if isinstance(status, int):
            wrapped = _synthetic_response_for_status(status)
            headers = getattr(pool_response, "headers", None)
            if headers is not None:
                wrapped.headers = dict(headers)
            return wrapped
    status = _status_from_urllib3_retry_reason(reason)
    if status is None:
        return None
    return _synthetic_response_for_status(status)


def _github_call_error_from_request_failure(
    purpose: str, error: requests.RequestException
) -> GitHubCallError:
    response = _response_from_request_retry_failure(error)
    if response is not None and is_retryable_github_http(response):
        return github_call_error_for_response(purpose, response)
    return _github_transport_call_error(purpose, error)


def _delivery_finish_response(response: requests.Response, purpose: str) -> requests.Response:
    status = _http_status_code(response)
    if status == 404:
        return response
    if status is not None and status in _GITHUB_OK_HTTP:
        return response
    if status is not None and is_retryable_github_http(response):
        raise github_call_error_for_response(purpose, response)
    response.raise_for_status()
    return response


def _delivery_invoke_http(
    call: Callable[..., requests.Response],
    purpose: str,
    *args: Any,
    **kwargs: Any,
) -> requests.Response:
    try:
        response = call(*args, **kwargs)
    except GitHubCallError:
        raise
    except requests.HTTPError as error:
        response = error.response
        if response is not None and is_retryable_github_http(response):
            raise github_call_error_for_response(purpose, response) from None
        raise
    except requests.RequestException as error:
        raise _github_call_error_from_request_failure(purpose, error) from None
    return _delivery_finish_response(response, purpose)


@contextmanager
def delivery_github_error_mapping(client: GitHubClient) -> Iterator[GitHubClient]:
    """During deferred publication delivery, map retryable GitHub HTTP to ``GitHubCallError``."""
    session = getattr(client, "session", None)
    if session is None:
        yield client
        return
    saved: dict[str, Callable[..., Any]] = {}

    def _wrap(verb: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> requests.Response:
            url = args[0] if args else kwargs.get("url", "")
            purpose = f"GitHub delivery {verb.upper()} {url}"
            return _delivery_invoke_http(original, purpose, *args, **kwargs)

        return wrapped

    for verb in ("get", "post", "patch", "delete"):
        original = getattr(session, verb, None)
        if not callable(original):
            continue
        saved[verb] = original
        setattr(session, verb, _wrap(verb, original))
    try:
        yield client
    finally:
        for verb, original in saved.items():
            setattr(session, verb, original)


@dataclass(frozen=True)
class PullRequestState:
    """Live pull request state needed at a mutation gate."""

    head_sha: str
    state: str | None
    merged: bool | None


@dataclass(frozen=True)
class PullRequestSummary:
    """Display details of a pull request. Title and author are untrusted text."""

    title: str | None
    author: str | None
    state: str | None
    merged: bool | None


def retrying_session(retries: int = 3) -> requests.Session:
    """Retry a transient 5xx or connection error with backoff: one GitHub 502 is not a failed run."""
    session = requests.Session()
    session.mount(
        "https://",
        HTTPAdapter(
            max_retries=Retry(
                total=retries,
                backoff_factor=1,
                status_forcelist=(500, 502, 503, 504),
                allowed_methods=frozenset({"GET", "POST", "PATCH", "DELETE"}),
                raise_on_status=True,
                respect_retry_after_header=False,
            )
        ),
    )
    return session


def call_github(
    session: requests.Session, method: str, path: str, purpose: str, body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return the JSON object GitHub answers with, or fail without quoting the exchange."""
    try:
        response = session.request(method, f"{GITHUB_API}{path}", json=body, timeout=10, allow_redirects=False)
    except requests.RequestException as error:
        raise _github_call_error_from_request_failure(purpose, error) from None
    if response.status_code not in (200, 201):
        raise github_call_error_for_response(purpose, response)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise GitHubCallError(f"{purpose} returned malformed JSON")
    return payload


def create_webhook(repo: str, url: str, secret: str, token: str) -> int:
    """Create the repository webhook and return its id. No retry, so it is never created twice."""
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    hook = call_github(session, "POST", f"/repos/{repo}/hooks", "GitHub webhook creation", {
        "name": "web",
        "active": True,
        "events": ["issue_comment", "pull_request"],
        "config": {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"},
    })
    return hook["id"]


def create_commit_status(
    repo: str,
    commit_hash: str,
    *,
    state: str,
    context: str,
    description: str,
    target_url: str | None,
    token: str,
) -> None:
    """Set one status on exactly this commit. GitHub shows the last one of each context.

    One retry only: the caller posts many, and a result that is late helps nobody.
    """
    if not _COMMIT_SHA.fullmatch(commit_hash):
        raise ValueError("a commit status needs a full 40-character git SHA")
    session = retrying_session(retries=1)
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    body = {"state": state, "context": context, "description": description}
    if target_url is not None:
        body["target_url"] = target_url
    call_github(session, "POST", f"/repos/{repo}/statuses/{commit_hash}", "GitHub commit status", body)


def get_pull_request_summary(repo: str, pr_number: int, token: str) -> PullRequestSummary:
    """Read one pull request for display. No retry: the caller can go on without it."""
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    payload = call_github(session, "GET", f"/repos/{repo}/pulls/{pr_number}", "GitHub pull request read")
    user = payload.get("user")
    title, state, merged = payload.get("title"), payload.get("state"), payload.get("merged")
    author = user.get("login") if isinstance(user, dict) else None
    return PullRequestSummary(
        title=title if isinstance(title, str) else None,
        author=author if isinstance(author, str) else None,
        state=state if isinstance(state, str) else None,
        merged=merged if isinstance(merged, bool) else None,
    )


class GitHubClient:
    """Minimal GitHub REST API client for PR comments."""

    def __init__(self, token: str):
        self.session = retrying_session()
        self.session.headers.update({
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        })
        # A GitHub App installation token brings its bot login, because it cannot read /user.
        self._token_login: str | None = getattr(token, "bot_login", None)

    def token_login(self) -> str:
        """Return the login that signs this token's comments; a personal token asks GET /user once."""
        if self._token_login is None:
            resp = self.session.get(f"{GITHUB_API}/user")
            resp.raise_for_status()
            login = resp.json().get("login")
            if not isinstance(login, str) or not login:
                raise ValueError("GitHub /user returned no login for the configured token")
            self._token_login = login
        return self._token_login

    def _pages(self, url: str) -> Iterator[list[dict]]:
        """Yield the pages of a listing.

        GitHub's ``Link`` header names a next page on every page but the last. The
        length of a page proves nothing: a page can be short and not be the last.
        """
        page = 1
        while True:
            resp = self.session.get(url, params={"page": page, "per_page": 100})
            resp.raise_for_status()
            items = resp.json()
            if not items:
                return
            yield items
            if not resp.links.get("next"):
                return
            page += 1

    def create_comment(self, repo: str, pr_number: int, body: str) -> int:
        """Create a PR comment. Returns comment_id."""
        url = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
        resp = self.session.post(url, json={"body": body})
        resp.raise_for_status()
        return resp.json()["id"]

    def update_comment(self, repo: str, comment_id: int, body: str) -> None:
        """Update an existing PR comment."""
        url = f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}"
        resp = self.session.patch(url, json={"body": body})
        resp.raise_for_status()

    def get_comment_body(self, repo: str, comment_id: int) -> str | None:
        """Fetch the body of one PR issue comment."""
        url = f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}"
        resp = self.session.get(url)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        body = resp.json().get("body")
        return body if isinstance(body, str) else None

    def owns_comment(self, repo: str, comment_id: int) -> bool:
        """Say whether the token owner wrote this comment. A deleted comment has no owner."""
        resp = self.session.get(f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}")
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return (resp.json().get("user") or {}).get("login") == self.token_login()

    def delete_comment(self, repo: str, comment_id: int) -> None:
        """Delete a PR comment."""
        url = f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}"
        resp = self.session.delete(url)
        resp.raise_for_status()

    def find_comments_by_body_substring(
        self, repo: str, pr_number: int, needle: str
    ) -> list[tuple[int, str]]:
        """Find ``(comment_id, author_login)`` for PR comments whose body contains ``needle``."""
        return [
            (comment["id"], comment["author_login"])
            for comment in self.find_comment_details_by_body_substring(
                repo, pr_number, needle
            )
        ]

    def find_comment_details_by_body_substring(
        self, repo: str, pr_number: int, needle: str
    ) -> list[dict[str, str | int]]:
        """Find PR comment details for comments whose body contains ``needle``."""
        if not needle:
            return []
        return [
            comment
            for comment in self._issue_comments(repo, pr_number)
            if needle in comment["body"]
        ]

    def bot_comments(
        self, repo: str, pr_number: int, matches: Callable[[str], bool]
    ) -> list[dict[str, Any]]:
        """Return the PR comments of the token owner whose body ``matches``, from one listing."""
        bot_login = self.token_login()
        return [
            comment
            for comment in self._issue_comments(repo, pr_number)
            if comment["author_login"] == bot_login and matches(comment["body"])
        ]

    def _issue_comments(self, repo: str, pr_number: int) -> Iterator[dict[str, Any]]:
        """Yield ``id``, ``author_login``, ``body`` and ``created_at`` of every PR comment."""
        url = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
        for comments in self._pages(url):
            for comment in comments:
                login = (comment.get("user") or {}).get("login")
                created_at = comment.get("created_at")
                yield {
                    "id": comment["id"],
                    "author_login": login if isinstance(login, str) else "",
                    "body": comment.get("body", ""),
                    "created_at": created_at if isinstance(created_at, str) else "",
                }

    def get_pr_changed_files(
        self,
        repo: str,
        pr_number: int,
        *,
        max_files: int | None = None,
    ) -> list[dict]:
        """Fetch changed files for a PR, failing boundedly when ``max_files`` is exceeded.

        Returns list of file dicts with 'filename', 'status', etc. HTTP failures
        propagate via ``raise_for_status`` before any limit handling.
        """
        url = f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}/files"
        files: list[dict] = []
        for batch in self._pages(url):
            if max_files is not None and len(files) + len(batch) > max_files:
                raise GitHubChangedFilesLimitExceeded(
                    f"pull request changed more than {max_files} files"
                )
            files.extend(batch)
        return files

    def get_pr_state(self, repo: str, pr_number: int) -> PullRequestState:
        """Get the live HEAD SHA, state, and merged flag for a PR."""
        url = f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}"
        resp = self.session.get(url)
        resp.raise_for_status()
        payload = resp.json()
        head_sha = (payload.get("head") or {}).get("sha")
        if not isinstance(head_sha, str) or not head_sha:
            raise ValueError("GitHub PR response returned no head sha")
        state = payload.get("state")
        merged = payload.get("merged")
        return PullRequestState(
            head_sha=head_sha,
            state=state if isinstance(state, str) else None,
            merged=merged if isinstance(merged, bool) else None,
        )

    def get_pr_head_sha(self, repo: str, pr_number: int) -> str:
        """Get the HEAD commit SHA for a PR."""
        return self.get_pr_state(repo, pr_number).head_sha

    def pr_has_approved_review(self, repo: str, pr_number: int, commit_hash: str) -> bool:
        """Require a current-head approval that the reviewer has not withdrawn."""
        url = f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}/reviews"
        latest_by_user: dict[int, tuple[str, bool]] = {}
        for reviews in self._pages(url):
            for review in reviews:
                user = review.get("user") or {}
                user_id = user.get("id")
                if user_id is None:
                    continue
                submitted_at = str(review.get("submitted_at") or "")
                state = str(review.get("state") or "")
                if state not in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
                    continue
                previous = latest_by_user.get(user_id)
                if previous is None or submitted_at >= previous[0]:
                    approved = state == "APPROVED" and review.get("commit_id") == commit_hash.lower()
                    latest_by_user[user_id] = (submitted_at, approved)
        return any(approved for _, approved in latest_by_user.values())


def find_bot_comments(
    client: GitHubClient,
    repo: str,
    pr_number: int,
    *rules: tuple[str, Callable[[str], bool]],
) -> list[dict[str, Any]]:
    """Return the PR comments of the token owner that fit a rule, each comment once.

    A rule is a text that the body must hold and a check that the body must pass. An
    empty text finds nothing. The result has the matches of the first rule first, and
    the matches of one rule in list order.
    """

    def fits(rule: tuple[str, Callable[[str], bool]], body: str) -> bool:
        needle, check = rule
        return bool(needle) and needle in body and check(body)

    lookup = getattr(client, "bot_comments", None)
    if callable(lookup):
        candidates = lookup(
            repo, pr_number, lambda body: any(fits(rule, body) for rule in rules)
        )
    else:
        bot_login = client.token_login()
        candidates = [
            comment
            for needle, _check in rules
            for comment in _search_comments(client, repo, pr_number, needle)
            if comment["author_login"] == bot_login
        ]
    found: dict[int, dict[str, Any]] = {}
    for rule in rules:
        for comment in candidates:
            if not fits(rule, comment["body"]):
                continue
            if type(comment["id"]) is not int:
                raise ValueError("GitHub comment search returned no integer id")
            found.setdefault(comment["id"], comment)
    return list(found.values())


def _search_comments(
    client: GitHubClient, repo: str, pr_number: int, needle: str
) -> list[dict[str, Any]]:
    """Search one text with a client that has no ``bot_comments``: only test fakes do this."""
    detail_search = getattr(client, "find_comment_details_by_body_substring", None)
    if callable(detail_search):
        return list(detail_search(repo, pr_number, needle))
    body_search = getattr(client, "find_comments_by_body_substring", None)
    get_body = getattr(client, "get_comment_body", None)
    if not callable(body_search) or not callable(get_body):
        return []
    return [
        {"id": comment_id, "author_login": author_login, "body": get_body(repo, comment_id) or ""}
        for comment_id, author_login in body_search(repo, pr_number, needle)
    ]


def get_pull_request(pr_api_url: str, token: str) -> dict:
    """Fetch one PR document for immutable SHA and fork checks."""
    response = GitHubClient(token).session.get(pr_api_url, timeout=10)
    response.raise_for_status()
    return response.json()

def get_collaborator_permission(repo: str, username: str, token: str) -> str:
    """Return GitHub's raw permission level; callers own the policy."""
    response = GitHubClient(token).session.get(f"{GITHUB_API}/repos/{repo}/collaborators/{username}/permission", timeout=10)
    if response.status_code == 404: return "none"
    response.raise_for_status()
    return str(response.json().get("permission", "none"))


def comment_url(repo: str, pr_number: int, comment_id: int) -> str:
    """Return a stable browser URL for a PR issue comment."""
    return f"https://github.com/{repo}/pull/{pr_number}#issuecomment-{comment_id}"
