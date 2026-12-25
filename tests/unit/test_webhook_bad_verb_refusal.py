# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook handling for invalid tf comment grammar (replaces unknown-verb refusal)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from src.core.models import RepoSettings
from src.domain.formatters.command_audit import append_audit_row, command_usage_line
from src.services.webhook import handler as webhook
from tests.helpers.fake_locks_table import FakeLocksTable

_FULL_SHA = "a" * 40
_GUID_A = "38355582-3487-2086-500a-1b2c3d4e5f60"
_GUID_B = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
_GUID_C = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"

SETTINGS = RepoSettings(
    trigger_id="trigger",
    repo_name="org/repo",
    git_url="https://github.com/org/repo.git",
    secret="secret",
    ssm_openci_tf_github_token="/openci-tf/clone-token/test",
)


def _event(command: str, *, comment_id: int = 42, delivery: str = _GUID_A) -> dict[str, object]:
    return {
        "trigger_id": "trigger",
        "headers": {
            "X-GitHub-Event": "issue_comment",
            "X-GitHub-Delivery": delivery,
        },
        "body": json.dumps({
            "action": "created",
            "comment": {"id": comment_id, "body": command, "user": {"login": "alice"}},
            "issue": {"number": 7, "pull_request": {"url": "https://api.github.example/pr/7"}},
            "repository": {"full_name": "org/repo"},
        }),
    }


def _wire_webhook(monkeypatch, comments: dict[int, dict[str, object]] | None = None):
    """Wire the webhook to one pull request; `comments` holds the bot comments on it."""
    posted: list[tuple[str, str]] = []
    deleted: list[int] = []
    comments = {} if comments is None else comments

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
            comment_id = 9000 + len(posted)
            comments[comment_id] = {
                "id": comment_id,
                "author_login": "openci-bot",
                "body": body,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            return comment_id

        def delete_comment(self, _repo, comment_id):
            deleted.append(comment_id)
            comments.pop(comment_id, None)

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, repo, pr, needle):
            return [
                (comment["id"], comment["author_login"])
                for comment in self.find_comment_details_by_body_substring(repo, pr, needle)
            ]

        def find_comment_details_by_body_substring(self, _repo, _pr, needle):
            return [dict(comment) for comment in comments.values() if needle in comment["body"]]

        def get_comment_body(self, _repo, comment_id):
            comment = comments.get(comment_id)
            return comment["body"] if comment else None

        def update_comment(self, _repo, comment_id, body):
            comments[comment_id]["body"] = body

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


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("tf banana", "unknown verb: 'banana'"),
        # GitHub drops an unescaped <name> from the comment it shows.
        ("tf drift", "tf drift is only supported as tf drift pipeline &lt;name&gt;"),
        # The parser accepts this one; the run request refuses it.
        ("tf plan /etc", "invalid folder path: '/etc'"),
        ("tf ghp_" + "a" * 36, "unknown verb: '***'"),
    ],
)
def test_reply_contains_the_parser_message(monkeypatch, command, message):
    posted, _deleted = _wire_webhook(monkeypatch)

    response = webhook.handler(_event(command), None)

    assert json.loads(response["body"])["reason"] == "invalid_command"
    reply = next(text for text, _ in posted if "command not accepted" in text)
    assert f"openci-tf rejected the command: {message}." in reply
    assert command_usage_line() in reply


def test_bad_command_does_not_sleep(monkeypatch):
    posted, _deleted = _wire_webhook(monkeypatch)
    slept: list[float] = []
    monkeypatch.setattr(time, "sleep", slept.append)

    response = webhook.handler(_event("tf banana"), None)

    assert response["statusCode"] == 200
    assert any("command not accepted" in text for text, _ in posted)
    assert slept == []


@pytest.mark.parametrize("next_command", ["tf plan infra/vpc", "tf kiwi"])
def test_next_command_removes_the_old_reply(monkeypatch, next_command):
    comments: dict[int, dict[str, object]] = {}
    _wire_webhook(monkeypatch, comments)
    monkeypatch.setattr(webhook, "start_run_from_request", lambda *_: ("run-id-test", True))

    webhook.handler(_event("tf banana"), None)
    replies = [cid for cid, comment in comments.items() if "command not accepted" in comment["body"]]
    assert len(replies) == 1
    comments[replies[0]]["created_at"] = "2026-08-18T10:03:00+00:00"

    webhook.handler(_event("thanks", comment_id=43, delivery=_GUID_B), None)
    assert replies[0] in comments

    response = webhook.handler(_event(next_command, comment_id=44, delivery=_GUID_C), None)
    assert response["statusCode"] == 200
    assert replies[0] not in comments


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
