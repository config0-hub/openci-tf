# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook handling for invalid tf comment grammar (replaces unknown-verb refusal)."""

from __future__ import annotations

import json

import pytest

from src.core.models import RepoSettings
from src.domain.formatters.command_audit import append_audit_row
from src.services.webhook import handler as webhook
from tests.helpers.fake_locks_table import FakeLocksTable

_FULL_SHA = "a" * 40
_GUID_A = "38355582-3487-2086-500a-1b2c3d4e5f60"

SETTINGS = RepoSettings(
    trigger_id="trigger",
    repo_name="org/repo",
    git_url="https://github.com/org/repo.git",
    secret="secret",
    ssm_openci_tf_github_token="/openci-tf/clone-token/test",
)


def _event(command: str, *, comment_id: int = 42) -> dict[str, object]:
    return {
        "trigger_id": "trigger",
        "headers": {
            "X-GitHub-Event": "issue_comment",
            "X-GitHub-Delivery": _GUID_A,
        },
        "body": json.dumps({
            "action": "created",
            "comment": {"id": comment_id, "body": command, "user": {"login": "alice"}},
            "issue": {"number": 7, "pull_request": {"url": "https://api.github.example/pr/7"}},
            "repository": {"full_name": "org/repo"},
        }),
    }


def _wire_webhook(monkeypatch):
    posted: list[tuple[str, str]] = []
    deleted: list[int] = []

    def fake_get_pr(*_):
        return {
            "state": "open",
            "merged": False,
            "head": {"sha": _FULL_SHA, "repo": {"full_name": "org/repo"}},
            "base": {"repo": {"full_name": "org/repo"}},
        }

    class FakeClient:
        def __init__(self, _token):
            pass

        def create_comment(self, repo, pr, body):
            posted.append((body, f"{repo}#{pr}"))
            return 9000 + len(posted)

        def delete_comment(self, _repo, comment_id):
            deleted.append(comment_id)

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, *_args, **_kwargs):
            return []

        def find_comment_details_by_body_substring(self, *_args, **_kwargs):
            return []

        def get_comment_body(self, *_args, **_kwargs):
            return None

        def update_comment(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(webhook, "GitHubClient", FakeClient)
    monkeypatch.setattr(webhook, "locks_table", FakeLocksTable)
    monkeypatch.setattr(webhook, "get_repo_settings", lambda _: SETTINGS)
    monkeypatch.setattr(webhook, "get_github_token", lambda _: "token")
    monkeypatch.setattr(webhook, "get_pull_request", fake_get_pr)
    monkeypatch.setattr(webhook, "get_collaborator_permission", lambda *_: "write")
    monkeypatch.setattr(webhook.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        webhook,
        "start_run_from_request",
        lambda *_: (_ for _ in ()).throw(AssertionError("must not start run")),
    )
    return posted, deleted


def test_webhook_invalid_unknown_tf_verb_gets_audit_and_transient_help(monkeypatch):
    posted, deleted = _wire_webhook(monkeypatch)
    command = "tf frobnicate terraform/primary/ap-northeast-1/04-cloudwatch-log-group"

    response = webhook.handler(_event(command), None)

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["message"] == "Event ignored"
    assert body["reason"] == "invalid_command"
    audit_body = next(text for text, _ in posted if "## openci-tf commands" in text)
    assert "| `tf frobnicate terraform/primary/ap-northeast-1/04-cloudwatch-log-group` | not supported |" in audit_body
    help_body = next(text for text, _ in posted if "command not accepted" in text)
    assert help_body.startswith("## openci-tf: command not accepted")
    assert 42 in deleted


def test_webhook_silently_ignores_non_tf_comment(monkeypatch):
    posted, deleted = _wire_webhook(monkeypatch)

    response = webhook.handler(_event("please run a plan when you can"), None)

    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"message": "Event ignored"}
    assert posted == []
    assert deleted == []


def test_expired_transient_help_cleanup_does_not_delete_poisoned_audit_comment():
    audit_body = append_audit_row(
        None,
        command_text="tf banana",
        status="not supported",
        repo_name="org/repo",
        pr_number=7,
        delivery_id="delivery-1",
    ).replace(
        "tf banana",
        "tf banana <!-- openci-tf:transient-help delivery:poison -->",
    )
    deleted: list[int] = []

    class Client:
        def token_login(self):
            return "openci-bot"

        def find_comment_details_by_body_substring(self, _repo, _pr, needle):
            assert needle == "<!-- openci-tf:transient-help delivery:"
            return [
                {
                    "id": 100,
                    "author_login": "openci-bot",
                    "body": audit_body,
                    "created_at": "2026-08-18T10:03:00+00:00",
                }
            ]

        def delete_comment(self, _repo, comment_id):
            deleted.append(comment_id)

    webhook._delete_expired_transient_help_comments(
        Client(),
        "org/repo",
        7,
        now=webhook.datetime.fromisoformat("2026-08-18T10:03:11+00:00"),
    )

    assert deleted == []


@pytest.mark.parametrize(
    "command",
    [
        "tf plan infra/vpc extra-arg",
        "tf plan",
    ],
)
def test_webhook_invalid_tf_syntax_gets_audit_not_refusal(monkeypatch, command):
    posted, deleted = _wire_webhook(monkeypatch)

    response = webhook.handler(_event(command), None)

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["reason"] == "invalid_command"
    assert any("## openci-tf commands" in text for text, _ in posted)
    assert not any("refused" in text for text, _ in posted)
    assert 42 in deleted


@pytest.mark.parametrize("command,reason", [
    ("tf destroy a,b", "multi-folder destroy is not supported; use tf destroy pipeline <name>"),
    ("tf plan --destroy infra/a, infra/b", "expected: tf plan --destroy <folder-or-csv>"),
    ("tf plan --destroy all", "use explicit folder CSV targets such as tf plan --destroy infra/a,infra/b"),
    ("tf plan --destroy", "tf plan --destroy requires a folder target"),
    ("tf plan --destroy infra/a,", "expected: tf plan --destroy <folder-or-csv>"),
    ("tf plan --destroy pipeline", "expected: tf plan --destroy pipeline <name>"),
    ("tf report pipeline data", "report is not supported for pipelines"),
    ("tf apply pipeline data step 0", "pipeline step must be an integer >= 1"),
    ("tf drift infra/vpc", "tf drift is only supported as tf drift pipeline <name>"),
    ("tf apply confirm private-input", "confirm token must be 6-8 lowercase hex characters"),
    ("tf plan pipeline @private-input", "invalid pipeline name"),
    ("tf @private-input", "unknown verb"),
])
def test_transient_help_explains_syntax_without_echoing_input(monkeypatch, command, reason):
    posted, deleted = _wire_webhook(monkeypatch)
    response = webhook.handler(_event(command), None)
    assert json.loads(response["body"])["reason"] == "invalid_command"
    (audit, _), (help_body, _) = posted
    assert "| not supported |" in audit
    assert reason in help_body.splitlines()[2]
    assert "private-input" not in help_body
    assert "tf destroy <folder-or-csv>" not in help_body
    assert help_body.endswith(f"<!-- openci-tf:transient-help delivery:{_GUID_A} -->")
    assert deleted == [9002, 42]


def test_unclassified_parse_error_stays_private(monkeypatch):
    posted, _ = _wire_webhook(monkeypatch)

    def fail(_info):
        raise webhook.ParseError("private detail")

    monkeypatch.setattr(webhook, "_parse_issue_comment", fail)
    webhook.handler(_event("tf plan infra/vpc"), None)
    assert "command not accepted" in posted[-1][0]
    assert "private detail" not in posted[-1][0]
