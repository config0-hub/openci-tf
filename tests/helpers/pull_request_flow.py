# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drive a signed webhook delivery to its PR comments through the real code.

The webhook, run start, resolve, render and finalize handlers run for real on the
rendered state machine. AWS and Git are fakes, and GitHub is ``FakeGitHub``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.platform.aws import dynamo, ssm
from src.services.orchestration import start_run
from src.services.render import handler as render
from src.services.resolve import validate_and_resolve as resolve
from src.services.webhook import handler as webhook
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, PULL_UPDATED_AT, REPO, FakeGitHub
from tests.helpers.fake_locks_table import FakeLocksTable
from tests.helpers.read_outer_walk import RUN_ID, ReadRun

DELIVERY = "38355582-3487-2086-500a-1b2c3d4e5f60"
TOKEN_PATH = "/openci-tf/clone-token/org-repo-control"
_SECRET_PATH = "/openci-tf/install/openci-tf/webhook_secret"
_SECRET = "webhook-secret"
_REAL = {
    resolve: ("get_github_token", "_changed_files_for_pinned_pr"),
    render: (
        "get_github_token",
        "GitHubClient",
        "_delete_and_repost",
        "_delete_and_repost_unmanaged",
        "_delete_generated_comment",
        "_delete_transient_status_comment",
        "delete_acknowledged_command_comment",
    ),
}


class PullRequestFlow:
    """One registered repository with a webhook, five folders and one open PR."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, clone: Path, github: FakeGitHub, credential: str, folders: list[str]
    ) -> None:
        real = {(module, name): getattr(module, name) for module, names in _REAL.items() for name in names}
        self.github = github
        self.read_run = ReadRun(monkeypatch, clone, folders)
        for (module, name), function in real.items():
            monkeypatch.setattr(module, name, function)
        self.parameters = {TOKEN_PATH: credential, _SECRET_PATH: _SECRET}
        self.parameter_reads: list[str] = []
        self.clone_tokens: list[str] = []
        self.settings_row: dict[str, Any] = {
            "pk": "repo",
            "sk": "trigger",
            "repo_name": REPO,
            "git_url": f"https://github.com/{REPO}.git",
            "webhook_secret_ssm": _SECRET_PATH,
            "ssm_openci_tf_github_token": TOKEN_PATH,
            "upstream_urls": {name: f"https://downloads.example/{name}" for name in ("tofu", "tfsec", "infracost")},
        }
        self.executions: list[dict[str, Any]] = []
        self._claims: dict[str, str] = {}
        self._runs: dict[str, dict[str, Any]] = {}

        def read_parameter(path: str, with_decryption: bool = True) -> str:
            self.parameter_reads.append(path)
            return self.parameters[path]

        def clone_with(*_: Any, token: str, **__: Any) -> str:
            self.clone_tokens.append(token)
            return str(clone)

        read_arn = "arn:aws:states:us-east-1:123456789012:stateMachine:openci-tf-plan"
        monkeypatch.setenv("STEP_FUNCTION_ARN", read_arn)
        monkeypatch.setenv("PLAN_STEP_FUNCTION_ARN", read_arn)
        monkeypatch.setenv("PLAN_DESTROY_STEP_FUNCTION_ARN", read_arn)
        monkeypatch.setenv("DRIFT_STEP_FUNCTION_ARN", read_arn)
        monkeypatch.setenv("REPORT_STEP_FUNCTION_ARN", read_arn)
        monkeypatch.setattr(ssm, "get_parameter", read_parameter)
        monkeypatch.setattr(dynamo, "get_parameter", read_parameter)
        monkeypatch.setattr(
            dynamo, "_table", lambda _: SimpleNamespace(get_item=lambda Key: {"Item": dict(self.settings_row)})
        )
        monkeypatch.setattr(webhook, "locks_table", FakeLocksTable)
        monkeypatch.setattr(resolve, "shallow_clone", clone_with)
        monkeypatch.setattr(start_run, "compose_outer_run_id", lambda *_: RUN_ID)
        monkeypatch.setattr(start_run, "claim_idempotent_run", self._claim)
        monkeypatch.setattr(start_run, "get_run", self._runs.get)
        monkeypatch.setattr(
            start_run,
            "attach_sfn_execution_arn",
            lambda run_id, arn: self._runs.__setitem__(run_id, {"sfn_execution_arn": arn}),
        )
        monkeypatch.setattr(start_run, "update_run_status", lambda *_: None)
        monkeypatch.setattr(start_run.boto3, "client", lambda *_: SimpleNamespace(start_execution=self._start))

    def _claim(self, _trigger: str, key: str, *, run_record: dict[str, Any], **_: Any) -> tuple[str, bool]:
        created = key not in self._claims
        return self._claims.setdefault(key, run_record["run_id"]), created

    def _start(self, *, input: str, name: str, **_: Any) -> dict[str, str]:
        self.executions.append(json.loads(input))
        return {"executionArn": f"arn:aws:states:us-east-1:123456789012:execution:openci-tf:{name}"}

    def deliver(
        self, event_type: str, payload: dict[str, Any], *, delivery: str = DELIVERY, signature: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps({"repository": {"full_name": REPO}, **payload})
        signed = "sha256=" + hmac.new(_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
        response = webhook.handler(
            {
                "requestContext": {},
                "pathParameters": {"trigger_id": "trigger"},
                "headers": {
                    "X-GitHub-Event": event_type,
                    "X-GitHub-Delivery": delivery,
                    "X-Hub-Signature-256": signature or signed,
                },
                "body": body,
            },
            None,
        )
        return response["statusCode"], json.loads(response["body"])

    def pull_request(
        self, action: str, *, sender: str = "alice", sha: str = HEAD_SHA, head_repo: str = REPO,
        changes: dict[str, Any] | None = None, **options: Any
    ) -> tuple[int, dict[str, Any]]:
        """Deliver a PR event. ``changes`` replaces fields of its pull request."""
        return self.deliver(
            "pull_request",
            {
                "action": action,
                "sender": {"login": sender},
                "pull_request": {
                    "number": PR_NUMBER,
                    "url": f"https://api.github.com/repos/{REPO}/pulls/{PR_NUMBER}",
                    "user": {"login": "alice"},
                    "updated_at": PULL_UPDATED_AT,
                    "head": {"sha": sha, "repo": {"full_name": head_repo}},
                    "base": {"repo": {"full_name": REPO}},
                    **(changes or {}),
                },
            },
            **options,
        )

    def comment(self, body: str, **options: Any) -> tuple[int, dict[str, Any]]:
        comment_id = self.github.add_comment("alice", body)
        return self.deliver(
            "issue_comment",
            {
                "action": "created",
                "comment": {"id": comment_id, "body": body, "user": {"login": "alice"}},
                "issue": {
                    "number": PR_NUMBER,
                    "pull_request": {"url": f"https://api.github.com/repos/{REPO}/pulls/{PR_NUMBER}"},
                },
            },
            **options,
        )

    def run_execution(self, definition: dict[str, Any]) -> str:
        """Walk the only started execution and return the name of its last state."""
        [execution] = self.executions
        return self.read_run.start(definition, **execution)

    def planned_folders(self) -> list[list[str]]:
        return [[item["folder"] for item in items] for items in self.read_run.maps]
