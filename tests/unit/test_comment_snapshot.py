# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How often a render lists the PR comments, and what a second run on the PR does to it."""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import boto3
import pytest
import requests

from src.services.render.handler import handler

_BOT = "openci-bot"
_ACCOUNT = "123456789012"
_COMMENTS = "/repos/org/repo/issues/7/comments"
_ONE_COMMENT = "/repos/org/repo/issues/comments/"
_FOLDERS = ["infra/a", "infra/b", "infra/c"]
_TEN_FOLDERS = [f"infra/{number}" for number in range(10)]


def _marker(folder: str, comment_type: str = "plan") -> str:
    return f"comment_object_id: org/repo:::pr-7::{comment_type}:{folder}"


def _response(payload: Any, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


class _PullRequest:
    """The bot's comments of one pull request, at the HTTP session.

    ``calls`` counts the GitHub calls of the render. ``then`` holds what another run does
    right after this render posted or deleted the comment with a marker.
    """

    def __init__(self, *markers: str) -> None:
        self.comments: dict[int, str] = {}
        self.calls: Counter[str] = Counter()
        self.then: dict[tuple[str, str], Callable[[], Any]] = {}
        self._last_id = 100
        for marker in markers:
            self.add(f"## Old result\n\n{marker}")

    def add(self, body: str) -> int:
        self._last_id += 1
        self.comments[self._last_id] = body
        return self._last_id

    def ids(self, marker: str) -> list[int]:
        return [
            comment_id
            for comment_id, body in self.comments.items()
            if body.splitlines()[-1] == marker
        ]

    def remove(self, marker: str) -> None:
        for comment_id in self.ids(marker):
            del self.comments[comment_id]

    def replace(self, marker: str, text: str) -> int:
        self.remove(marker)
        return self.add(f"{text}\n\n{marker}")

    def request(
        self, _session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> requests.Response:
        path = url.removeprefix("https://api.github.com")
        if (method, path) == ("GET", "/user"):
            self.calls["login"] += 1
            return _response({"login": _BOT})
        if (method, path) == ("GET", _COMMENTS):
            self.calls["list"] += 1
            return _response(
                [
                    {
                        "id": comment_id,
                        "user": {"login": _BOT},
                        "body": body,
                        "created_at": "2027-01-15T08:00:00Z",
                    }
                    for comment_id, body in self.comments.items()
                ]
            )
        if (method, path) == ("POST", _COMMENTS):
            self.calls["post"] += 1
            body = kwargs["json"]["body"]
            comment_id = self.add(body)
            self._other_run("post", body)
            return _response({"id": comment_id})
        assert method == "DELETE" and path.startswith(_ONE_COMMENT), (method, path)
        self.calls["delete"] += 1
        deleted = self.comments.pop(int(path.removeprefix(_ONE_COMMENT)), None)
        if deleted is None:
            return _response({"message": "Not Found"}, status=404)
        self._other_run("delete", deleted)
        return _response(None)

    def _other_run(self, call: str, body: str) -> None:
        act = self.then.pop((call, body.splitlines()[-1]), None)
        if act is not None:
            act()


@pytest.fixture
def render(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[_PullRequest, dict[str, Any]], dict[str, Any]]:
    """Run the handler on a pull request, with an empty lock table and no run registry."""
    aws = MagicMock()
    aws.get_parameter.return_value = {"Parameter": {"Value": "clone-token"}}
    aws.Table.return_value.get_item.return_value = {}
    monkeypatch.setattr(boto3, "client", lambda *_args, **_kwargs: aws)
    monkeypatch.setattr(boto3, "resource", lambda *_args, **_kwargs: aws)
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp-bucket")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)

    def run(pull_request: _PullRequest, event: dict[str, Any]) -> dict[str, Any]:
        monkeypatch.setattr(
            requests.Session,
            "request",
            lambda session, method, url, **kwargs: pull_request.request(
                session, method, url, **kwargs
            ),
        )
        return handler(event, None)

    return run


def _event(action: str = "plan", **fields: Any) -> dict[str, Any]:
    webhook = {
        "repo_name": "org/repo",
        "pr_number": 7,
        "commit_hash": "a" * 40,
        "trigger_id": "trigger-1",
        "action": action,
        "comment_id": 42,
        "comment_body": f"tf {action} --all",
        **fields.pop("webhook", {}),
    }
    return {
        "webhook_info": webhook,
        "settings": {"ssm_openci_tf_github_token": "/openci-tf/clone-token/test"},
        "action": action,
        "run_id": "1800000000500.782994e3",
        "all_flag": True,
        "affected_flag": False,
        "skipped": [],
        **fields,
    }


def _placeholder(folders: list[str]) -> dict[str, Any]:
    return _event(
        placeholder=True,
        map_items=[{"folder": folder, "account_id": _ACCOUNT} for folder in folders],
        outcomes=[],
    )


def _final(folders: list[str], skipped: tuple[str, ...] = (), **fields: Any) -> dict[str, Any]:
    return _event(
        # A folder that never reached its plan has no artifacts to read.
        outcomes=[
            {
                "folder": folder,
                "status": "infrastructure_error",
                "error": "inner execution failed",
                "execution_id": f"exec-{number}",
                "account_id": _ACCOUNT,
            }
            for number, folder in enumerate(folders)
        ],
        skipped=[
            {
                "folder": folder,
                "status": "in_progress",
                "error": "Run already in progress (exec exec-other).",
                "account_id": _ACCOUNT,
            }
            for folder in skipped
        ],
        **fields,
    )


@pytest.mark.parametrize(
    ("event", "listings", "posts"),
    [
        pytest.param(_placeholder(["infra/a"]), 2, 2, id="placeholder-1-folder"),
        pytest.param(_placeholder(_TEN_FOLDERS), 2, 11, id="placeholder-10-folders"),
        # One folder gets no summary, but an old summary goes.
        pytest.param(_final(["infra/a"]), 2, 1, id="final-1-folder"),
        pytest.param(_final(_TEN_FOLDERS), 2, 11, id="final-10-folders"),
        pytest.param(
            _final(_TEN_FOLDERS[:9], skipped=("infra/9",)), 3, 11, id="final-1-of-10-skipped"
        ),
    ],
)
def test_one_listing_for_all_locked_folders(
    render: Callable[..., dict[str, Any]], event: dict[str, Any], listings: int, posts: int
) -> None:
    """One listing for the folders this run holds, one for each skipped folder, one for ``all``."""
    pull_request = _PullRequest()

    render(pull_request, event)

    assert pull_request.calls == {"login": 1, "list": listings, "post": posts}


@pytest.mark.parametrize(
    ("event", "first_call", "replaced"),
    [
        pytest.param(
            _placeholder(_FOLDERS),
            ("post", _marker("infra/a")),
            [_marker("all")],
            id="placeholder",
        ),
        pytest.param(
            _final(_FOLDERS[:2], skipped=("infra/c",)),
            ("post", _marker("infra/a")),
            [_marker("infra/c"), _marker("all")],
            id="final",
        ),
        # The plan preview goes first, then the aggregate comment is replaced.
        pytest.param(
            _final(
                ["infra/a"],
                action="apply",
                webhook={
                    "pipeline": "network",
                    "pipeline_step_index": 1,
                    "pipeline_step_count": 2,
                },
            ),
            ("delete", _marker("all")),
            [_marker("all", "apply")],
            id="pipeline-apply",
        ),
    ],
)
def test_skipped_folder_and_all_summary_take_a_fresh_listing(
    render: Callable[..., dict[str, Any]],
    event: dict[str, Any],
    first_call: tuple[str, str],
    replaced: list[str],
) -> None:
    """Another run replaces these comments during the render, and the render finds the new ones."""
    pull_request = _PullRequest(_marker("all"), *replaced)
    other_run: list[int] = []
    pull_request.then[first_call] = lambda: other_run.extend(
        pull_request.replace(marker, "## Comment of another run") for marker in replaced
    )

    render(pull_request, event)

    assert len(other_run) == len(replaced)
    assert not set(other_run) & set(pull_request.comments)
    assert [len(pull_request.ids(marker)) for marker in replaced] == [1] * len(replaced)


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_placeholder(_FOLDERS), id="placeholder"),
        pytest.param(_final(_FOLDERS), id="final"),
    ],
)
def test_404_on_a_kept_id_does_not_stop_the_render(
    render: Callable[..., dict[str, Any]], event: dict[str, Any]
) -> None:
    """The old comment of the second folder goes away after the listing and before its delete."""
    markers = [_marker(folder) for folder in [*_FOLDERS, "all"]]
    pull_request = _PullRequest(*markers)
    old_comments = set(pull_request.comments)
    pull_request.then["post", _marker("infra/a")] = lambda: pull_request.remove(
        _marker("infra/b")
    )

    render(pull_request, event)

    assert not old_comments & set(pull_request.comments)
    assert [len(pull_request.ids(marker)) for marker in markers] == [1] * len(markers)


def test_two_runs_can_leave_one_old_comment(render: Callable[..., dict[str, Any]]) -> None:
    """An accepted outcome, until the folder runs again.

    A second run finds ``infra/b`` locked and replaces its comment while this run posts
    ``infra/a``. The list of this run is older than that reply, so the reply stays.
    """
    pull_request = _PullRequest(_marker("infra/a"), _marker("infra/b"))
    reply: list[int] = []
    pull_request.then["post", _marker("infra/a")] = lambda: reply.append(
        pull_request.replace(_marker("infra/b"), "Run already in progress (exec exec-0).")
    )

    render(pull_request, _final(["infra/a", "infra/b"]))

    left_over, result = pull_request.ids(_marker("infra/b"))
    assert [left_over] == reply
    assert "inner execution failed" in pull_request.comments[result]
    assert len(pull_request.ids(_marker("infra/a"))) == 1

    render(pull_request, _final(["infra/b"]))

    assert len(pull_request.ids(_marker("infra/b"))) == 1
    assert not {left_over, result} & set(pull_request.comments)
