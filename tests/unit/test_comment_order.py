# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The order in which a render replaces its managed PR comments."""
from __future__ import annotations

import hashlib
from typing import Any

import boto3
import pytest
import requests

from src.services.render.handler import handler

_COMMIT = "a" * 40
_COMMAND_COMMENT_ID = 4242
_BOT = "openci-bot"
_FOLDERS = ["infra/a", "infra/b", "infra/c"]
_ACCOUNT = "123456789012"


class _Aws:
    """An empty lock table and the clone token."""

    def resource(self, service: str, **_kwargs: Any) -> "_Aws":
        assert service == "dynamodb"
        return self

    def Table(self, _name: str) -> "_Aws":
        return self

    def client(self, service: str, **_kwargs: Any) -> "_Aws":
        assert service == "ssm"
        return self

    def get_parameter(self, **_kwargs: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "clone-token"}}

    def get_item(self, **_kwargs: Any) -> dict[str, Any]:
        return {}

    def delete_item(self, **_kwargs: Any) -> dict[str, Any]:
        return {}


class _Response:
    status_code = 200
    links: dict[str, Any] = {}

    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def json(self) -> Any:
        return self.payload

    def raise_for_status(self) -> None:
        return None


def _marker(folder: str) -> str:
    return f"comment_object_id: org/repo:::pr-7::plan:{folder}"


def _legacy_tag(folder: str) -> str:
    digest = hashlib.md5(f"org/repo7folder-{folder}".encode()).hexdigest()
    return f"#openci-tf:::tag::{digest}"


class _GitHub:
    """One pull request that still holds the comments of two older runs.

    ``order`` gets one line for each managed comment that is deleted or posted.
    """

    def __init__(self) -> None:
        self.order: list[str] = []
        self.comments: list[dict[str, Any]] = []
        self.managed: dict[int, str] = {}
        self._add(_COMMAND_COMMENT_ID, "octocat", "tf plan --all")
        # The list has the summary first and the last folder next, and each marker
        # comment before the older tag comment, so list order is not the answer.
        for number, folder in enumerate(["all", *reversed(_FOLDERS)]):
            self._add_managed(500 + number, f"marker {folder}", _marker(folder))
            self._add_managed(600 + number, f"tag {folder}", _legacy_tag(folder))
        # A second marker comment for one folder: both go, in list order.
        self._add_managed(700, "second marker infra/b", _marker("infra/b"))
        # A user who quotes a marker keeps the comment.
        self._add(800, "octocat", f"why is this here?\n\n{_marker('infra/a')}")

    def _add(self, comment_id: int, login: str, body: str) -> None:
        self.comments.append(
            {
                "id": comment_id,
                "user": {"login": login},
                "body": body,
                "created_at": "2027-01-15T08:00:00Z",
            }
        )

    def _add_managed(self, comment_id: int, name: str, last_line: str) -> None:
        self._add(comment_id, _BOT, f"## Old result\n\n{last_line}")
        self.managed[comment_id] = name

    def request(
        self, _session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> _Response:
        path = url.removeprefix("https://api.github.com")
        if (method, path) == ("GET", "/user"):
            return _Response({"login": _BOT})
        if (method, path) == ("GET", "/repos/org/repo/issues/7/comments"):
            first_page = (kwargs.get("params") or {}).get("page", 1) == 1
            return _Response(list(self.comments) if first_page else [])
        if (method, path) == ("POST", "/repos/org/repo/issues/7/comments"):
            body = kwargs["json"]["body"]
            new_id = 9000 + len(self.comments)
            self._add(new_id, _BOT, body)
            last = body.splitlines()[-1]
            assert last.startswith("<!-- ") and last.endswith(" -->"), last
            self.order.append(f"post {last[5:-4]}")
            return _Response({"id": new_id})
        if (method, path) == ("POST", f"/repos/org/repo/statuses/{_COMMIT}"):
            return _Response({"id": 1})
        assert method == "DELETE", (method, path)
        comment_id = int(path.removeprefix("/repos/org/repo/issues/comments/"))
        assert comment_id in {comment["id"] for comment in self.comments}
        self.comments = [item for item in self.comments if item["id"] != comment_id]
        if comment_id in self.managed:
            self.order.append(f"delete {self.managed[comment_id]}")
        return _Response(None)


def _event(**fields: Any) -> dict[str, Any]:
    return {
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": _COMMIT,
            "trigger_id": "trigger-1",
            "action": "plan",
            "comment_id": _COMMAND_COMMENT_ID,
            "comment_body": "tf plan --all",
        },
        "settings": {"ssm_openci_tf_github_token": "/openci-tf/clone-token/test"},
        "action": "plan",
        "run_id": "1800000000500.782994e3",
        "execution_arn": (
            f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf-outer:run-1"
        ),
        "folders": _FOLDERS,
        "all_flag": True,
        "affected_flag": False,
        **fields,
    }


def _outcome(folder: str) -> dict[str, Any]:
    # A folder that never reached its plan has no artifacts to read.
    return {
        "folder": folder,
        "status": "infrastructure_error",
        "error": "inner execution failed",
        "execution_id": f"exec-{folder[-1]}",
        "account_id": _ACCOUNT,
    }


_PLACEHOLDER = _event(
    placeholder=True,
    map_items=[{"folder": folder, "account_id": _ACCOUNT} for folder in _FOLDERS],
    skipped=[],
    outcomes=[],
)
_ALL_RAN = _event(outcomes=[_outcome(folder) for folder in _FOLDERS], skipped=[])
_LAST_SKIPPED = _event(
    outcomes=[_outcome(folder) for folder in _FOLDERS[:2]],
    skipped=[
        {
            "folder": "infra/c",
            "status": "in_progress",
            "error": "Run already in progress (exec exec-other).",
            "account_id": _ACCOUNT,
        }
    ],
)


_LAST_AND_LIST = [
    "delete tag infra/c",
    "delete marker infra/c",
    "post comment_object_id: org/repo:::pr-7::plan:infra/c",
    "delete tag all",
    "delete marker all",
    "post comment_object_id: org/repo:::pr-7::plan:all",
]
# Another run holds the last folder. Its comment and the shared list stay.
_SKIP_NOTICE_AND_LIST = [
    "post comment_object_id: org/repo:::pr-7::plan:./skipped/infra/c",
    "post comment_object_id: org/repo:::pr-7::plan:./skipped",
]


@pytest.mark.parametrize(
    ("event", "ending"),
    [
        pytest.param(_PLACEHOLDER, _LAST_AND_LIST, id="placeholder"),
        pytest.param(_ALL_RAN, _LAST_AND_LIST, id="final-all-ran"),
        pytest.param(_LAST_SKIPPED, _SKIP_NOTICE_AND_LIST, id="final-last-skipped"),
    ],
)
def test_managed_comment_order_for_three_folders(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, Any], ending: list[str]
) -> None:
    """One comment at a time: the tag matches, the marker matches, then the new one."""
    aws, github = _Aws(), _GitHub()
    monkeypatch.setattr(boto3, "client", aws.client)
    monkeypatch.setattr(boto3, "resource", aws.resource)
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda session, method, url, **kwargs: github.request(
            session, method, url, **kwargs
        ),
    )
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp-bucket")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)

    handler(event, None)

    assert github.order == [
        "delete tag infra/a",
        "delete marker infra/a",
        "post comment_object_id: org/repo:::pr-7::plan:infra/a",
        "delete tag infra/b",
        "delete marker infra/b",
        "delete second marker infra/b",
        "post comment_object_id: org/repo:::pr-7::plan:infra/b",
        *ending,
    ]
    assert 800 in {comment["id"] for comment in github.comments}
