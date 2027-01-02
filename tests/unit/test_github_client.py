# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub client helpers."""

import io
import json
from datetime import datetime, timezone
from typing import Any, Callable, cast
from unittest.mock import Mock, patch

import pytest
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.response import HTTPResponse

from src.domain.formatters.command_audit import (
    append_audit_row,
    format_commands_run_marker,
)
from src.domain.github.comment_object_id import (
    format_comment_object_marker,
    legacy_folder_suffix,
    legacy_opaque_tag,
)
from src.platform.github import command_audit
from src.platform.github.client import (
    GITHUB_API,
    GitHubCallError,
    GitHubClient,
    delivery_github_error_mapping,
    find_bot_comments,
    get_collaborator_permission,
    get_pull_request,
)
from src.platform.github.command_comment_cleanup import (
    delete_stale_confirm_token_comments,
)
from src.services.render import comments as render_comments
from src.services.webhook import handler as webhook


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


def _page(payload: Any, *, next_page: int | None = None) -> requests.Response:
    """One GitHub answer. Only a listing page that is not the last names a next one."""
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(payload).encode()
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
        "commit_id": "a" * 40,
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
        lambda client: client.pr_has_approved_review("org/repo", 7, "a" * 40),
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


def _comment(
    number: int, body: str, *, login: str = "openci-bot", created_at: str = "2026-01-01T00:00:00Z"
) -> dict[str, Any]:
    return {"id": number, "body": body, "user": {"login": login}, "created_at": created_at}


class _PullRequest:
    """The comments of one pull request at the HTTP session, in pages of 100."""

    def __init__(self, comments: list[dict[str, Any]]):
        self.comments = comments
        self.calls: list[str] = []
        self.deleted: list[int] = []

    def client(self) -> GitHubClient:
        client = GitHubClient("token")
        client.session = cast(Any, self)
        return client

    def get(self, url: str, params: dict[str, int] | None = None) -> requests.Response:
        if url == f"{GITHUB_API}/user":
            self.calls.append("login")
            return _page({"login": "openci-bot"})
        assert url == f"{GITHUB_API}/repos/org/repo/issues/7/comments"
        assert params is not None and params["per_page"] == 100
        page = params["page"]
        self.calls.append(f"list {page}")
        end = page * 100
        return _page(
            self.comments[end - 100 : end],
            next_page=page + 1 if len(self.comments) > end else None,
        )

    def post(self, _url: str, json: dict[str, str]) -> requests.Response:
        return _page({"id": 9000, "body": json["body"]})

    def delete(self, url: str) -> requests.Response:
        self.deleted.append(int(url.rsplit("/", 1)[1]))
        self.comments = [item for item in self.comments if item["id"] != self.deleted[-1]]
        return _page({})

    def listing_gets(self) -> int:
        return sum(call.startswith("list ") for call in self.calls)


_PLAN_MARKER = format_comment_object_marker("org/repo", 7, "plan", "infra/a")
_LEGACY_SUFFIX = legacy_folder_suffix("infra/a")
_LEGACY_TAG = f"#{legacy_opaque_tag('org/repo', 7, _LEGACY_SUFFIX)}"
_HELP_PREFIX = webhook._TRANSIENT_HELP_MARKER_PREFIX
# An older release ended its progress comments with this line.
_STATUS_MARKER = "#openci-tf:::status_comment\trun-1\t3601"


def _delete_managed(client: GitHubClient) -> None:
    render_comments._delete_managed_comment(
        client, "org/repo", 7, _PLAN_MARKER, legacy_suffix=_LEGACY_SUFFIX
    )


@pytest.mark.parametrize(
    ("count", "deleted", "listing_gets"),
    [(0, [], 1), (99, [99], 1), (100, [100], 1), (101, [101], 2)],
)
def test_bot_comment_lookup_at_0_99_100_and_101_comments(
    count: int, deleted: list[int], listing_gets: int
):
    """The managed comment is the last one, so 101 comments need the second page."""
    comments = [_comment(number, "looks good", login="alice") for number in range(1, count)]
    if count:
        comments.append(_comment(count, f"## plan\n\n{_PLAN_MARKER}"))
    pull_request = _PullRequest(comments)

    _delete_managed(pull_request.client())

    assert pull_request.deleted == deleted
    assert pull_request.listing_gets() == listing_gets


def test_comment_with_both_markers_is_deleted_once():
    """100 comments on page 1. Two hold both markers, each with another one as its last line.

    The comment that ends with the legacy tag goes first, although it is listed second.
    """
    comments = [_comment(number, "looks good", login="alice") for number in range(1, 99)]
    comments.append(_comment(99, f"## plan\n\n{_LEGACY_TAG}\n\n{_PLAN_MARKER}"))
    comments.append(_comment(100, f"## plan\n\n{_PLAN_MARKER}\n\n{_LEGACY_TAG}"))
    pull_request = _PullRequest(comments)

    _delete_managed(pull_request.client())

    assert pull_request.deleted == [100, 99]
    assert pull_request.listing_gets() == 1


@pytest.mark.parametrize(
    ("delete", "comments", "deleted"),
    [
        pytest.param(
            _delete_managed,
            [
                _comment(1, f"why is this here?\n\n{_PLAN_MARKER}", login="alice"),
                _comment(2, f"{_PLAN_MARKER}\n\nthe marker is not the last line"),
                _comment(
                    3,
                    append_audit_row(
                        None,
                        command_text="tf banana",
                        status="not supported",
                        repo_name="org/repo",
                        pr_number=7,
                        delivery_id="delivery-1",
                    ).replace("tf banana", f"tf banana {_PLAN_MARKER}"),
                ),
                _comment(4, "comment_object_id:  org/repo:::pr-7::plan:infra/a"),
                _comment(5, f"## plan\n\n{_PLAN_MARKER}"),
            ],
            [5],
            id="managed",
        ),
        pytest.param(
            lambda client: render_comments._delete_transient_status_comment(
                client, "org/repo", 7, "run-1"
            ),
            [
                _comment(1, f"quoted\n\n{_STATUS_MARKER}", login="alice"),
                _comment(2, f"{_STATUS_MARKER}\n\nthe marker is not the last line"),
                _comment(3, f"in progress\n\n{_STATUS_MARKER}"),
            ],
            [3],
            id="status",
        ),
        pytest.param(
            lambda client: delete_stale_confirm_token_comments(
                client,
                "org/repo",
                7,
                "abc123",
                exclude_comment_ids={4},
                should_delete_body=lambda _body: True,
            ),
            [
                _comment(1, "tf apply confirm abc123", login="alice"),
                _comment(2, "tf apply confirm other9"),
                _comment(3, "tf apply confirm abc123"),
                _comment(4, "tf apply confirm abc123"),
            ],
            [3],
            id="stale-token-needs-its-own-token",
        ),
        pytest.param(
            lambda client: webhook._delete_bot_comments_with_marker(
                client, "org/repo", 7, f"{_HELP_PREFIX}delivery-1 -->"
            ),
            [
                _comment(1, f"quoted\n\n{_HELP_PREFIX}delivery-1 -->", login="alice"),
                _comment(2, f"help\n\n{_HELP_PREFIX}delivery-2 -->"),
                _comment(3, f"help\n\n{_HELP_PREFIX}delivery-1 -->"),
            ],
            [3],
            id="delivery-marker",
        ),
        pytest.param(
            lambda client: webhook._delete_expired_transient_help_comments(
                client, "org/repo", 7, now=datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)
            ),
            [
                _comment(1, f"quoted\n\n{_HELP_PREFIX}delivery-1 -->", login="alice"),
                _comment(2, f"help\n\n{_HELP_PREFIX}delivery-2 -->", created_at="2026-01-01T00:00:55Z"),
                _comment(3, f"help\n\n{_HELP_PREFIX}delivery-1 -->", created_at="2026-01-01T00:00:50Z"),
            ],
            [3],
            id="expired-help-uses-created-at",
        ),
    ],
)
def test_each_lookup_keeps_its_own_rule(
    delete: Callable[[GitHubClient], Any], comments: list[dict[str, Any]], deleted: list[int]
):
    pull_request = _PullRequest(comments)

    delete(pull_request.client())

    assert pull_request.deleted == deleted
    assert pull_request.calls[:2] == ["login", "list 1"]


def test_bot_comment_lookup_with_an_empty_text_finds_nothing():
    pull_request = _PullRequest([_comment(1, "every body holds the empty text")])
    client = pull_request.client()

    assert find_bot_comments(client, "org/repo", 7, ("", lambda _body: True)) == []
    assert len(client.bot_comments("org/repo", 7, lambda _body: True)) == 1


def test_audit_lookup_returns_sorted_ids():
    audit_body = append_audit_row(
        None,
        command_text="tf plan infra/a",
        status="accepted",
        repo_name="org/repo",
        pr_number=7,
        delivery_id="delivery-1",
    )
    marker = format_commands_run_marker("org/repo", 7)
    pull_request = _PullRequest(
        [
            _comment(30, audit_body),
            _comment(10, audit_body, login="alice"),
            _comment(20, audit_body),
            _comment(5, f"no audit heading\n\n{marker}"),
        ]
    )

    ids = command_audit._bot_authored_marker_ids(pull_request.client(), "org/repo", 7, marker)

    assert ids == [20, 30]
    assert pull_request.calls == ["login", "list 1"]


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


_PR_URL = f"{GITHUB_API}/repos/org/repo/pulls/7"


def _answer_reads(monkeypatch, status: int, body: bytes) -> Mock:
    """Give every attempt of a read the same answer, without the wait between attempts."""
    monkeypatch.setattr("urllib3.util.retry.time.sleep", lambda _seconds: None)
    make_request = Mock(side_effect=lambda *_args, **_kwargs: _github_response(status, body))
    monkeypatch.setattr(HTTPConnectionPool, "_make_request", make_request)
    return make_request


def _assert_same_request(make_request: Mock, path: str) -> None:
    """The headers and the 10 s limit of one read."""
    make_request.assert_called_once()
    request = make_request.call_args
    assert request.args[1:3] == ("GET", path)
    assert request.kwargs["headers"]["Authorization"] == "token secret"
    assert request.kwargs["headers"]["Accept"] == "application/vnd.github.v3+json"
    assert request.kwargs["timeout"].connect_timeout == 10
    assert request.kwargs["timeout"].read_timeout == 10


@pytest.mark.parametrize("status", [200, 403, 404, 502])
def test_pr_read_statuses(monkeypatch, status: int):
    make_request = _answer_reads(monkeypatch, status, b'{"state": "open"}')
    if status == 200:
        assert get_pull_request(_PR_URL, "secret") == {"state": "open"}
        _assert_same_request(make_request, "/repos/org/repo/pulls/7")
        return
    with pytest.raises(requests.RequestException) as raised:
        get_pull_request(_PR_URL, "secret")
    # The webhook answers a tf command on an unreadable PR like one on a closed PR.
    unreadable = status in {403, 404}
    assert webhook._is_unreadable_pr_error(raised.value) is unreadable
    if unreadable:
        assert raised.value.response is not None
        assert raised.value.response.status_code == status
        assert make_request.call_count == 1


@pytest.mark.parametrize("status", [200, 403, 404, 502])
def test_permission_read_statuses(monkeypatch, status: int):
    make_request = _answer_reads(monkeypatch, status, b'{"permission": "write"}')
    if status in {200, 404}:
        expected = "write" if status == 200 else "none"
        assert get_collaborator_permission("org/repo", "alice", "secret") == expected
        _assert_same_request(make_request, "/repos/org/repo/collaborators/alice/permission")
        return
    with pytest.raises(requests.RequestException):
        get_collaborator_permission("org/repo", "alice", "secret")


def test_pr_read_retries_502_then_returns_the_pr():
    answers = [
        _github_response(502, b'{"message": "Bad Gateway"}'),
        _github_response(200, b'{"state": "open"}'),
    ]
    with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
        assert get_pull_request(_PR_URL, "secret") == {"state": "open"}
    assert make_request.call_count == 2


def test_create_comment_does_not_retry_a_4xx():
    client = GitHubClient("token")
    answers = [_github_response(422, b'{"message": "Validation Failed"}')]
    with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
        with pytest.raises(requests.HTTPError):
            client.create_comment("org/repo", 56, "apply intent")
    assert make_request.call_count == 1


@pytest.mark.parametrize("status", [429, 502, 503])
def test_delivery_create_comment_maps_retryable_http_to_github_call_error(status: int) -> None:
    client = GitHubClient("token")
    body = _github_response(status, b'{"message": "try again"}')
    answers = [body] if status == 429 else [body] * 4
    with delivery_github_error_mapping(client):
        with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
            with pytest.raises(GitHubCallError) as raised:
                client.create_comment("org/repo", 56, "apply intent")
    assert raised.value.status_code == status
    assert raised.value.rate_limited == (status == 429)
    assert make_request.call_count == len(answers)


def test_delivery_create_comment_maps_exhausted_502_retries_to_github_call_error() -> None:
    client = GitHubClient("token")
    answers = [
        _github_response(502, b'{"message": "Bad Gateway"}'),
        _github_response(502, b'{"message": "Bad Gateway"}'),
        _github_response(502, b'{"message": "Bad Gateway"}'),
        _github_response(502, b'{"message": "Bad Gateway"}'),
    ]
    with delivery_github_error_mapping(client):
        with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers) as make_request:
            with pytest.raises(GitHubCallError) as raised:
                client.create_comment("org/repo", 56, "apply intent")
    assert raised.value.status_code == 502
    assert make_request.call_count == 4


def test_delivery_get_maps_429_to_github_call_error() -> None:
    client = GitHubClient("token")
    answers = [_github_response(429, b'{"message": "rate limited"}')]
    with delivery_github_error_mapping(client):
        with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers):
            with pytest.raises(GitHubCallError) as raised:
                client.session.get(f"{GITHUB_API}/repos/org/repo/issues/7/comments")
    assert raised.value.status_code == 429
    assert raised.value.rate_limited is True


def test_delivery_create_comment_maps_connection_failure_to_github_call_error() -> None:
    client = GitHubClient("token")

    def _closed(*_args: object, **_kwargs: object) -> HTTPResponse:
        raise requests.exceptions.ConnectionError("Connection aborted")

    with delivery_github_error_mapping(client):
        with patch.object(HTTPConnectionPool, "_make_request", side_effect=_closed):
            with pytest.raises(GitHubCallError) as raised:
                client.create_comment("org/repo", 56, "apply intent")
    assert raised.value.status_code is None
    assert "ConnectionError" in str(raised.value)
