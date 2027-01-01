# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The stored intent record, the intent clones, the token reads and the refused pull requests."""
from __future__ import annotations

from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from src.domain.github.comment_object_id import format_intent_marker
from src.domain.intent.models import FolderPlanPin, IntentRecord
from src.services.intent import confirm, create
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
        self.tokens = {_TOKEN_PATH: "clone-token\n"}
        self.require_approval = False
        self.enable_apply = False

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
        return {"Parameter": {"Value": self.tokens[Name]}}

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        if Key["pk"].startswith("intent#"):
            [item] = [item for item in self.puts if item["pk"] == Key["pk"]]
            return {"Item": item}
        if Key["pk"] == "repo":
            return {
                "Item": {
                    "sk": Key["sk"],
                    "repo_name": "org/repo",
                    "git_url": "https://github.com/org/repo.git",
                    "ssm_openci_tf_github_token": _TOKEN_PATH,
                    "require_approval": self.require_approval,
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
                "poweruser_role_name": "openci-tf-executor-poweruser",
                "external_id": "openci-tf-0123456789abcdef",
                "enable_apply": self.enable_apply,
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
        self.pull_request: dict[str, Any] | Exception = {
            "head": {"sha": _COMMIT},
            "state": "open",
            "merged": False,
        }
        self.comments: dict[int, dict[str, Any]] = {
            _COMMAND_COMMENT_ID: self._comment(_COMMAND_COMMENT_ID, "octocat", "tf apply")
        }
        self.calls: list[str] = []
        self.authorizations: set[str] = set()
        self.sessions: list[requests.Session] = []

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
        if session not in self.sessions:
            self.sessions.append(session)
        path = url.removeprefix("https://api.github.com")
        self.calls.append(f"{method} {path}")
        comment_id = int(path.rsplit("/", 1)[1]) if "/issues/comments/" in path else 0
        if (method, path) == ("GET", "/user"):
            return _Response({"login": "openci-bot"})
        if (method, path) == ("GET", "/repos/org/repo/pulls/7"):
            if isinstance(self.pull_request, Exception):
                raise self.pull_request
            return _Response(self.pull_request)
        if (method, path) == ("GET", "/repos/org/repo/pulls/7/reviews"):
            return _Response([])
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
    requested_by="octocat",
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
    """The first read fails, the next one works: the PR gets the unreadable-PR answer."""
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
    audit, refusal = github.comments.values()
    assert "not supported" in audit["body"]
    assert "openci-tf could not read this pull request from GitHub." in refusal["body"]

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


_CREATE_REASON = "GitHub could not be read; intent ignored"
_CONFIRM_REASON = "GitHub could not be read; confirmation ignored"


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


@pytest.fixture
def clone_tokens(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """A clone with one configured folder. The list holds the token of each clone."""
    config = tmp_path / "infra/a/.openci_tf/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("account_alias: target\n", encoding="utf-8")
    tokens: list[str] = []

    def shallow_clone(_url: str, *, token: str, **_kwargs: Any) -> str:
        tokens.append(token)
        return str(tmp_path)

    monkeypatch.setattr(create, "resolve_rules", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(create, "shallow_clone", shallow_clone)
    monkeypatch.setattr(create, "cleanup_clone", lambda _clone_dir: None)
    return tokens


def test_missing_destroy_plan_reply_names_the_required_preview(
    aws: _Aws, github: _GitHub, clone_tokens: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.domain.intent.plan_lookup import PlanLookupResult

    aws.enable_apply = True
    (tmp_path / "infra/a/.openci_tf/config.yaml").write_text(
        "account_alias: target\ndestroy:\n  allow: true\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", lambda **kw: PlanLookupResult(match=None)
    )
    event = _event(action="destroy")
    event["webhook_info"]["comment_body"] = "tf destroy infra/a"
    result = create_handler(event, None)
    assert result["intent_failed"] and not aws.puts
    [response] = github.comments.values()
    assert "## tf destroy refused" in response["body"]
    assert "no fresh plan — run tf plan --destroy infra/a first" in response["body"]


def test_one_token_read_per_create(
    aws: _Aws, github: _GitHub, clone_tokens: list[str]
) -> None:
    """The PR check, the clone, the approval check and the answer share one client."""
    aws.require_approval = True

    result = create_handler(_event(), object())

    assert result["intent_failures"] == [_REACHED_THE_GATES]
    assert clone_tokens == ["clone-token"]
    assert "GET /repos/org/repo/pulls/7/reviews" in github.calls
    assert _COMMAND_COMMENT_ID not in github.comments
    assert aws.token_paths == [_TOKEN_PATH]
    assert len(github.sessions) == 1

    # Nothing is kept for the next call, so a rotated token works at once.
    aws.tokens[_TOKEN_PATH] = "rotated-token"
    github.comments[_COMMAND_COMMENT_ID] = github._comment(
        _COMMAND_COMMENT_ID, "octocat", "tf apply"
    )
    create_handler(_event(), object())
    assert clone_tokens == ["clone-token", "rotated-token"]
    assert aws.token_paths == [_TOKEN_PATH, _TOKEN_PATH]
    assert len(github.sessions) == 2


def test_one_token_read_per_confirm(
    monkeypatch: pytest.MonkeyPatch, aws: _Aws, github: _GitHub, clone_tokens: list[str], tmp_path: Path
) -> None:
    """The PR check, the rules, the answer and the comment clean-up share one client."""
    from src.domain.intent.plan_lookup import PlanLookupResult

    aws.enable_apply = True
    (tmp_path / "infra/a/.openci_tf/config.yaml").write_text(
        "account_alias: target\napply:\n  allow: true\n", encoding="utf-8"
    )
    record = replace(
        _MINIMAL,
        expires_at=4_000_000_000,
        folder_pins=(replace(_FULL.folder_pins[0], plan_artifact_name="plan.tfplan"),),
        requested_comment_id=_COMMAND_COMMENT_ID,
        requested_comment_body="tf apply infra/a",
        intent_comment_id=4343,
    )
    put_intent(record)
    prompt = f"## Confirm this apply\n{format_intent_marker('apply', record.token)}"
    github.comments[4343] = github._comment(4343, "openci-bot", prompt)
    rules_tokens: list[str] = []

    def resolve_rules(_url: str, *, token: str, **_kwargs: Any) -> tuple[None, None]:
        rules_tokens.append(token)
        return None, None

    monkeypatch.setattr(confirm, "resolve_rules", resolve_rules)
    monkeypatch.setattr("src.domain.intent.gates.find_pinned_plan_run", lambda **kw: PlanLookupResult(None))

    result = confirm_handler(_event(confirm_token=record.token), object())

    assert result["intent_failures"] == ["Pinned plan is no longer valid. Run a fresh plan."]
    assert rules_tokens == ["clone-token"]
    assert clone_tokens == ["clone-token"]
    # The prompt itself says why, so no second comment and no usable command stay behind.
    [answer] = github.comments.values()
    assert answer["id"] == 4343 and "Pinned plan is no longer valid" in answer["body"]
    assert record.token not in answer["body"]
    assert aws.token_paths == [_TOKEN_PATH]
    assert len(github.sessions) == 1


def test_create_clones_with_the_token_of_the_stored_settings(
    aws: _Aws, github: _GitHub, clone_tokens: list[str]
) -> None:
    """The registration changed after the webhook: the event still names the old path."""
    event = _event()
    event["settings"]["ssm_openci_tf_github_token"] = "/openci-tf/clone-token/old"
    aws.tokens["/openci-tf/clone-token/old"] = "old-token"

    result = create_handler(event, object())

    assert result["intent_failures"] == [_REACHED_THE_GATES]
    assert clone_tokens == ["clone-token"]
    assert github.authorizations == {"token old-token"}


_BOTH_HANDLERS = pytest.mark.parametrize(
    ("handler", "ignored"),
    [
        pytest.param(create_handler, "intent", id="create"),
        pytest.param(confirm_handler, "confirmation", id="confirm"),
    ],
)


@_BOTH_HANDLERS
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(requests.ConnectionError("proxy secret-host is down"), id="no-answer"),
        pytest.param({"message": "Server Error"}, id="answer-without-a-pull-request"),
    ],
)
def test_github_error_is_reported_as_a_github_error(
    aws: _Aws, github: _GitHub, handler: Any, ignored: str, answer: Any
) -> None:
    github.pull_request = answer
    event = _event(confirm_token="0a1b2c3d")
    event["webhook_info"]["comment_body"] = "tf apply confirm 0a1b2c3d"

    result = handler(event, object())

    assert result == {
        **event,
        "confirm_token": None,
        "intent_failed": True,
        "intent_failures": [f"GitHub could not be read; {ignored} ignored"],
    }
    assert aws.run_statuses == ["failed"]
    # The command stays refused: its comment is gone, and the audit row says so.
    audit, refusal = github.comments.values()
    assert "not supported" in audit["body"]
    assert refusal["body"].startswith(
        "## tf apply refused\n\n"
        "- openci-tf could not read this pull request from GitHub. "
        "Post the command again to retry.\n\n**Requested command:** `tf apply confirm <redacted>`"
    )
    for text in ("closed", "merged", "secret-host", "0a1b2c3d"):
        assert text not in refusal["body"]


@_BOTH_HANDLERS
@pytest.mark.parametrize(
    "state",
    [
        pytest.param({"state": "closed", "merged": False}, id="closed"),
        pytest.param({"state": "closed", "merged": True}, id="merged"),
    ],
)
def test_closed_pr_keeps_its_message(
    aws: _Aws, github: _GitHub, handler: Any, ignored: str, state: dict[str, Any]
) -> None:
    github.pull_request = {"head": {"sha": _COMMIT}, **state}

    result = handler(_event(confirm_token="0a1b2c3d"), object())

    assert result["intent_failures"] == [f"pull request is not open; {ignored} ignored"]
    assert aws.run_statuses == ["failed"]
    _audit, rejection = github.comments.values()
    assert rejection["body"] == (
        "openci-tf ignored the command because this pull request is closed or merged. "
        "Commands must be posted on an open pull request.\n\n"
        "Ignored command ([your comment](https://github.com/org/repo/pull/7#issuecomment-4242)): "
        "`tf apply infra/a`"
    )
