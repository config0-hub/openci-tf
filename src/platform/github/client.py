# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub API client for PR comment operations."""

from __future__ import annotations

from dataclasses import dataclass

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

GITHUB_API = "https://api.github.com"


class GitHubChangedFilesLimitExceeded(ValueError):
    """Raised when changed-file pagination exceeds a caller-provided cap."""


@dataclass(frozen=True)
class PullRequestState:
    """Live pull request state needed at a mutation gate."""

    head_sha: str
    state: str | None
    merged: bool | None


class GitHubClient:
    """Minimal GitHub REST API client for PR comments."""

    def __init__(self, token: str):
        self.session = requests.Session()
        # Every GitHub call retries a transient 5xx or connection error with backoff: one GitHub 502 is not a failed run.
        self.session.mount(
            "https://",
            HTTPAdapter(
                max_retries=Retry(
                    total=3,
                    backoff_factor=1,
                    status_forcelist=(500, 502, 503, 504),
                    allowed_methods=frozenset({"GET", "POST", "PATCH", "DELETE"}),
                    raise_on_status=True,
                    respect_retry_after_header=False,
                )
            ),
        )
        self.session.headers.update({
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        })
        self._token_login: str | None = None

    def token_login(self) -> str:
        """Return the login of the token owner (GET /user); cached per client."""
        if self._token_login is None:
            resp = self.session.get(f"{GITHUB_API}/user")
            resp.raise_for_status()
            login = resp.json().get("login")
            if not isinstance(login, str) or not login:
                raise ValueError("GitHub /user returned no login for the configured token")
            self._token_login = login
        return self._token_login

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
        url = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
        matches: list[dict[str, str | int]] = []
        page = 1
        while True:
            resp = self.session.get(url, params={"page": page, "per_page": 100})
            resp.raise_for_status()
            comments = resp.json()
            if not comments:
                break
            for comment in comments:
                if needle in comment.get("body", ""):
                    login = (comment.get("user") or {}).get("login")
                    created_at = comment.get("created_at")
                    matches.append(
                        {
                            "id": comment["id"],
                            "author_login": login if isinstance(login, str) else "",
                            "body": comment.get("body", ""),
                            "created_at": created_at if isinstance(created_at, str) else "",
                        }
                    )
            page += 1
        return matches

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
        page = 1
        per_page = 100
        while True:
            resp = self.session.get(url, params={"page": page, "per_page": per_page})
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            if max_files is not None and len(files) + len(batch) > max_files:
                raise GitHubChangedFilesLimitExceeded(
                    f"pull request changed more than {max_files} files"
                )
            files.extend(batch)
            page += 1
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

    def pr_has_approved_review(self, repo: str, pr_number: int) -> bool:
        """Return True when at least one reviewer has APPROVED as their latest review."""
        url = f"{GITHUB_API}/repos/{repo}/pulls/{pr_number}/reviews"
        latest_by_user: dict[int, tuple[str, str]] = {}
        page = 1
        while True:
            resp = self.session.get(url, params={"per_page": 100, "page": page})
            resp.raise_for_status()
            reviews = resp.json()
            if not reviews:
                break
            for review in reviews:
                user = review.get("user") or {}
                user_id = user.get("id")
                if user_id is None:
                    continue
                submitted_at = str(review.get("submitted_at") or "")
                state = str(review.get("state") or "")
                previous = latest_by_user.get(user_id)
                if previous is None or submitted_at >= previous[0]:
                    latest_by_user[user_id] = (submitted_at, state)
            if len(reviews) < 100:
                break
            page += 1
        return any(state == "APPROVED" for _, state in latest_by_user.values())


def get_pull_request(pr_api_url: str, token: str) -> dict:
    """Fetch one PR document for immutable SHA and fork checks."""
    response = requests.get(pr_api_url, headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}, timeout=10)
    response.raise_for_status()
    return response.json()

def get_collaborator_permission(repo: str, username: str, token: str) -> str:
    """Return GitHub's raw permission level; callers own the policy."""
    response = requests.get(f"{GITHUB_API}/repos/{repo}/collaborators/{username}/permission", headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}, timeout=10)
    if response.status_code == 404: return "none"
    response.raise_for_status()
    return str(response.json().get("permission", "none"))


def comment_url(repo: str, pr_number: int, comment_id: int) -> str:
    """Return a stable browser URL for a PR issue comment."""
    return f"https://github.com/{repo}/pull/{pr_number}#issuecomment-{comment_id}"
