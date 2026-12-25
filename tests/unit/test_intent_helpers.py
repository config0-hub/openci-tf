# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The stored intent record, the intent clones and a token read that fails."""
from __future__ import annotations

from dataclasses import fields
from pathlib import Path
from typing import Any

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from src.domain.intent.models import FolderPlanPin, IntentRecord
from src.services.intent import create
from src.services.intent.handler import confirm_handler, create_handler
from src.services.intent.registry import put_intent

_COMMIT = "a" * 40
_TOKEN_PATH = "/openci-tf/clone-token/test"
_COMMAND_COMMENT_ID = 4242


class _Aws:
    """The settings, registry and lock tables, and one SSM parameter."""

    name = "table"

    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.run_statuses: list[str] = []
        # One error per failing token read, in order. Later reads succeed.
        self.token_errors: list[Exception] = []
        self.token_paths: list[str] = []

    def resource(self, service: str, **_kwargs: Any) -> "_Aws":
        assert service == "dynamodb"
        return self

    def Table(self, _name: str) -> "_Aws":
        return self

    def client(self, service: str, **_kwargs: Any) -> "_Aws":
        assert service == "ssm"
        return self

    def get_parameter(self, *, Name: str, **_kwargs: Any) -> dict[str, Any]:
        self.token_paths.append(Name)
        if self.token_errors:
            raise self.token_errors.pop(0)
        return {"Parameter": {"Value": "clone-token\n"}}

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        if Key["pk"] == "repo":
            return {
                "Item": {
                    "sk": Key["sk"],
                    "repo_name": "org/repo",
                    "git_url": "https://github.com/org/repo.git",
                    "ssm_openci_tf_github_token": _TOKEN_PATH,
                    "upstream_urls": {
                        "tofu": "https://downloads.example/tofu",
                        "tfsec": "https://downloads.example/tfsec",
                        "infracost": "https://downloads.example/infracost",
                    },
                }
            }
        assert Key == {"pk": "account", "sk": "target"}
        return {
            "Item": {
                "account_id": "123456789012",
                "role_name": "openci-tf-executor-readonly",
                "external_id": "openci-tf-0123456789abcdef",
                "enable_apply": False,
            }
        }

    def put_item(self, *, Item: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        self.puts.append(Item)
        return {}

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        status = kwargs["ExpressionAttributeValues"].get(":status")
        if status is not None:
            self.run_statuses.append(status)
        return {"Attributes": {"version": 1}}


class _Response:
    status_code = 200
    links: dict[str, Any] = {}

    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def json(self) -> Any:
        return self.payload

    def raise_for_status(self) -> None:
        return None


class _GitHub:
    """One open pull request with the user's command comment."""

    def __init__(self) -> None:
        self.comments: dict[int, dict[str, Any]] = {
            _COMMAND_COMMENT_ID: self._comment(_COMMAND_COMMENT_ID, "octocat", "tf apply")
        }
        self.calls: list[str] = []
        self.authorizations: set[str] = set()

    @staticmethod
    def _comment(comment_id: int, login: str, body: str) -> dict[str, Any]:
        return {
            "id": comment_id,
            "user": {"login": login},
            "body": body,
            "created_at": "2027-01-15T08:00:00Z",
        }

    def request(
        self, session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> _Response:
        self.authorizations.add(str(session.headers["Authorization"]))
        path = url.removeprefix("https://api.github.com")
        self.calls.append(f"{method} {path}")
        comment_id = int(path.rsplit("/", 1)[1]) if "/issues/comments/" in path else 0
        if (method, path) == ("GET", "/user"):
            return _Response({"login": "openci-bot"})
        if (method, path) == ("GET", "/repos/org/repo/pulls/7"):
            return _Response({"head": {"sha": _COMMIT}, "state": "open", "merged": False})
        if (method, path) == ("GET", "/repos/org/repo/issues/7/comments"):
            first_page = (kwargs.get("params") or {}).get("page", 1) == 1
            return _Response(list(self.comments.values()) if first_page else [])
        if (method, path) == ("POST", "/repos/org/repo/issues/7/comments"):
            new_id = 9000 + len(self.calls)
            self.comments[new_id] = self._comment(
                new_id, "openci-bot", kwargs["json"]["body"]
            )
            return _Response(self.comments[new_id])
        if method == "GET" and comment_id:
            return _Response(self.comments[comment_id])
        if method == "PATCH" and comment_id:
            self.comments[comment_id]["body"] = kwargs["json"]["body"]
            return _Response(self.comments[comment_id])
        if method == "DELETE" and comment_id:
            del self.comments[comment_id]
            return _Response(None)
        raise AssertionError(f"unexpected GitHub call: {method} {path}")


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    monkeypatch.setattr(boto3, "resource", fake.resource)
    monkeypatch.setattr(boto3, "client", fake.client)
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    return fake


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    fake = _GitHub()

    def request(
        session: requests.Session, method: str, url: str, **kwargs: Any
    ) -> _Response:
        return fake.request(session, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    return fake


def _event(**overrides: Any) -> dict[str, Any]:
    event = {
        "run_id": "1800000000500.9f72d5de",
        "action": "apply",
        "folders": ["infra/a"],
        "webhook_info": {
            "pr_number": 7,
            "trigger_id": "trigger-1",
            "repo_name": "org/repo",
            "commit_hash": _COMMIT,
            "comment_id": _COMMAND_COMMENT_ID,
            "comment_body": "tf apply infra/a",
            "delivery_id": "delivery-1",
        },
        "settings": {
            "git_url": "https://github.com/org/repo.git",
            "ssm_openci_tf_github_token": _TOKEN_PATH,
        },
    }
    event.update(overrides)
    return event


_MINIMAL = IntentRecord(
    token="0a1b2c3d",
    trigger_id="trigger-1",
    pr_number=7,
    action="apply",
    source_run_id="1800000000500.782994e3",
    folders=("infra/a",),
    commit_hash=_COMMIT,
    folder_pins=(),
    expires_at=1_800_000_600,
)
_FULL = IntentRecord(
    token="0a1b2c3d",
    trigger_id="trigger-1",
    pr_number=7,
    action="destroy",
    source_run_id="1800000000500.782994e3",
    folders=("infra/a", "infra/b"),
    commit_hash=_COMMIT,
    folder_pins=tuple(
        FolderPlanPin(
            folder=folder,
            source_run_id="1800000000500.782994e3",
            plan_sha256="b" * 64,
            plan_artifact_name="destroy.plan.tfplan",
            account_id="123456789012",
            tf_runtime="tofu:1.10.6",
            account_binding={"account_id": "123456789012", "max_ttl": 3600},
        )
        for folder in ("infra/a", "infra/b")
    ),
    expires_at=1_800_000_600,
    used=True,
    pipeline="proj1",
    step_index=2,
    step_count=4,
    pipeline_sha256="c" * 64,
    requested_comment_id=_COMMAND_COMMENT_ID,
    requested_comment_body="tf destroy pipeline proj1 step 2",
    intent_comment_id=4343,
    intent_id="intent-0011223344556677",
)
_REQUIRED_FIELDS = {
    "token",
    "trigger_id",
    "pr_number",
    "action",
    "source_run_id",
    "folders",
    "commit_hash",
    "folder_pins",
    "expires_at",
    "used",
}


@pytest.mark.parametrize(
    ("record", "stored_fields"),
    [
        pytest.param(_MINIMAL, _REQUIRED_FIELDS, id="minimal"),
        pytest.param(_FULL, {field.name for field in fields(IntentRecord)}, id="full"),
    ],
)
def test_record_mapper_equals_to_dict(
    aws: _Aws, record: IntentRecord, stored_fields: set[str]
) -> None:
    put_intent(record)

    [item] = aws.puts
    stored = {
        key: value
        for key, value in item.items()
        if key not in {"pk", "sk", "expire_ttl", "created_at"}
    }
    assert set(stored) == stored_fields
    assert stored == record.to_dict()


_FOLDER_REQUEST: dict[str, Any] = {"folders": ["infra/a"]}
_PIPELINE_REQUEST: dict[str, Any] = {
    "folders": [],
    "pipeline": "proj1",
    "pipeline_step": 1,
}
_REACHED_THE_GATES = "apply/destroy not enabled for account target (123456789012)"


@pytest.mark.parametrize(
    ("request_fields", "files", "answer"),
    [
        pytest.param(
            _FOLDER_REQUEST,
            {"infra/a/.openci_tf/config.yaml": "account_alias: target\n"},
            _REACHED_THE_GATES,
            id="folder-success",
        ),
        pytest.param(_FOLDER_REQUEST, {}, "unknown folder: infra/a", id="folder-error"),
        pytest.param(
            _PIPELINE_REQUEST,
            {
                "infra/a/.openci_tf/config.yaml": "account_alias: target\n",
                ".openci_tf/pipelines/proj1.yaml": "steps:\n  - folder: infra/a\n",
            },
            _REACHED_THE_GATES,
            id="pipeline-success",
        ),
        pytest.param(
            _PIPELINE_REQUEST,
            {
                "infra/a/.openci_tf/config.yaml": "account_alias: target\n",
                ".openci_tf/pipelines/proj1.yaml": "steps: []\n",
            },
            "pipeline steps must be a non-empty list",
            id="pipeline-error",
        ),
    ],
)
def test_clone_helpers_use_the_token_and_clean_up(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    aws: _Aws,
    github: _GitHub,
    request_fields: dict[str, Any],
    files: dict[str, str],
    answer: str,
) -> None:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    events: list[object] = []

    def shallow_clone(url: str, **kwargs: Any) -> str:
        events.append(("clone", url, kwargs))
        return str(tmp_path)

    monkeypatch.setattr(create, "resolve_rules", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(create, "shallow_clone", shallow_clone)
    monkeypatch.setattr(
        create, "cleanup_clone", lambda clone_dir: events.append(("cleanup", clone_dir))
    )

    result = create_handler(_event(**request_fields), object())

    assert result["intent_failures"] == [answer]
    assert events == [
        (
            "clone",
            "https://github.com/org/repo.git",
            {"repo_name": "org/repo", "commit_hash": _COMMIT, "token": "clone-token"},
        ),
        ("cleanup", str(tmp_path)),
    ]


def _assert_first_token_read_failure(
    handler: Any, event: dict[str, Any], reason: str, aws: _Aws, github: _GitHub
) -> None:
    """The first read fails, the next one works: the PR gets the closed-PR answer."""
    aws.token_errors = [ValueError("token is unreadable")]

    assert handler(event, object()) == {
        **event,
        "confirm_token": None,
        "intent_failed": True,
        "intent_failures": [reason],
    }
    assert aws.run_statuses == ["failed"]
    # The failure branch works with a client of its own.
    assert github.authorizations == {"token clone-token"}
    assert "GET /repos/org/repo/pulls/7" not in github.calls
    audit, rejection = github.comments.values()
    assert "not supported" in audit["body"]
    assert rejection["body"].startswith(
        "openci-tf ignored the command because this pull request is closed or merged."
    )

    # Any other error of that read is not caught.
    aws.token_errors = [
        ClientError({"Error": {"Code": "ThrottlingException"}}, "GetParameter")
    ]
    with pytest.raises(ClientError, match="ThrottlingException"):
        handler(event, object())
    assert aws.run_statuses == ["failed"]


def _assert_every_token_read_fails(
    handler: Any, event: dict[str, Any], reason: str, aws: _Aws, github: _GitHub
) -> None:
    """A bad token path fails on each read: nothing can be written to the PR."""
    event["settings"]["ssm_openci_tf_github_token"] = "/somewhere/else"

    assert handler(event, object()) == {
        **event,
        "confirm_token": None,
        "intent_failed": True,
        "intent_failures": [reason, "unable to update command audit"],
    }
    assert aws.run_statuses == ["failed"]
    assert aws.token_paths == []
    assert github.calls == []


_CREATE_REASON = "pull request is not open; intent ignored"
_CONFIRM_REASON = "pull request is not open; confirmation ignored"


def test_first_token_read_failure_in_create_handler(aws: _Aws, github: _GitHub) -> None:
    _assert_first_token_read_failure(
        create_handler, _event(), _CREATE_REASON, aws, github
    )


def test_bad_token_path_in_create_handler(aws: _Aws, github: _GitHub) -> None:
    _assert_every_token_read_fails(create_handler, _event(), _CREATE_REASON, aws, github)


def test_first_token_read_failure_in_confirm_handler(
    aws: _Aws, github: _GitHub
) -> None:
    _assert_first_token_read_failure(
        confirm_handler,
        _event(confirm_token="0a1b2c3d"),
        _CONFIRM_REASON,
        aws,
        github,
    )


def test_bad_token_path_in_confirm_handler(aws: _Aws, github: _GitHub) -> None:
    _assert_every_token_read_fails(
        confirm_handler,
        _event(confirm_token="0a1b2c3d"),
        _CONFIRM_REASON,
        aws,
        github,
    )
