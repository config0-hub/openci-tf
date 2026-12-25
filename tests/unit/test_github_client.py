# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub client helpers."""

import io
import json
from typing import Any, Callable
from unittest.mock import Mock, patch

import pytest
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.response import HTTPResponse

from src.platform.github.client import GITHUB_API, GitHubClient


def _github_response(status: int, body: bytes) -> HTTPResponse:
    return HTTPResponse(
        body=io.BytesIO(body),
        status=status,
        headers={"Content-Type": "application/json"},
        preload_content=False,
    )


def test_find_comment_details_by_body_substring_empty_needle_returns_empty():
    client = GitHubClient("token")
    client.session = Mock()
    assert client.find_comment_details_by_body_substring("org/repo", 7, "") == []
    client.session.get.assert_not_called()


def test_find_comments_by_body_substring_returns_author_logins():
    client = GitHubClient("token")
    client.session = Mock()
    pages = [
        Mock(status_code=200, json=lambda: [
            {"id": 1, "body": "please confirm ab12cd", "user": {"login": "alice"}},
            {"id": 2, "body": "tf apply confirm ab12cd", "user": {"login": "openci-bot"}},
            {"id": 3, "body": "unrelated", "user": {"login": "bob"}},
        ]),
        Mock(status_code=200, json=lambda: []),
    ]
    client.session.get.side_effect = pages
    assert client.find_comments_by_body_substring("org/repo", 7, "confirm ab12cd") == [
        (1, "alice"),
        (2, "openci-bot"),
    ]


def _page(items: list[dict[str, Any]], *, next_page: int | None = None) -> requests.Response:
    """One page of a GitHub listing. Only a page that is not the last names a next one."""
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(items).encode()
    if next_page is not None:
        response.headers["Link"] = (
            f'<{GITHUB_API}/listing?page={next_page}>; rel="next", '
            f'<{GITHUB_API}/listing?page={next_page}>; rel="last"'
        )
    return response


def _listed_item(number: int, state: str) -> dict[str, Any]:
    return {
        "id": number,
        "body": f"comment {number}",
        "user": {"id": 5, "login": "alice"},
        "filename": f"{number}.tf",
        "state": state,
        "submitted_at": f"2026-01-01T00:00:{number:02d}Z",
    }


_FIRST = _listed_item(1, "CHANGES_REQUESTED")
_SECOND = _listed_item(2, "APPROVED")
_LISTINGS = [
    pytest.param(
        lambda client: client.find_comments_by_body_substring("org/repo", 7, "comment"),
        [(1, "alice")],
        [(1, "alice"), (2, "alice")],
        id="comments",
    ),
    pytest.param(
        lambda client: client.get_pr_changed_files("org/repo", 7),
        [_FIRST],
        [_FIRST, _SECOND],
        id="changed-files",
    ),
    pytest.param(
        lambda client: client.pr_has_approved_review("org/repo", 7),
        False,
        True,
        id="reviews",
    ),
]


@pytest.mark.parametrize(("read", "one_page", "_two_pages"), _LISTINGS)
def test_one_page_without_next_makes_one_get(
    read: Callable[[GitHubClient], Any], one_page: Any, _two_pages: Any
):
    client = GitHubClient("token")
    client.session = Mock()
    client.session.get.side_effect = [_page([_FIRST]), _page([])]
    assert read(client) == one_page
    assert client.session.get.call_count == 1


@pytest.mark.parametrize(("read", "_one_page", "two_pages"), _LISTINGS)
def test_two_pages_with_next_make_two_gets(
    read: Callable[[GitHubClient], Any], _one_page: Any, two_pages: Any
):
    """The first page is short and still names a next one: its length does not end the listing."""
    client = GitHubClient("token")
    client.session = Mock()
    client.session.get.side_effect = [_page([_FIRST], next_page=2), _page([_SECOND]), _page([])]
    assert read(client) == two_pages
    assert [call.kwargs["params"]["page"] for call in client.session.get.call_args_list] == [1, 2]


def test_token_login_is_cached_per_client():
    client = GitHubClient("token")
    client.session = Mock()
    client.session.get.return_value = Mock(status_code=200, json=lambda: {"login": "openci-bot"})
    assert client.token_login() == "openci-bot"
    assert client.token_login() == "openci-bot"
    assert client.session.get.call_count == 1


def test_create_comment_retries_a_502_and_returns_the_comment_id():
    client = GitHubClient("token")
    answers = [
        _github_response(502, b'{"message": "Bad Gateway"}'),
        _github_response(201, b'{"id": 4242}'),
    ]
    with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
        comment_id = client.create_comment("org/repo", 56, "apply intent")
    assert comment_id == 4242
    assert make_request.call_count == 2


def test_create_comment_does_not_retry_a_4xx():
    client = GitHubClient("token")
    answers = [_github_response(422, b'{"message": "Validation Failed"}')]
    with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
        with pytest.raises(requests.HTTPError):
            client.create_comment("org/repo", 56, "apply intent")
    assert make_request.call_count == 1
