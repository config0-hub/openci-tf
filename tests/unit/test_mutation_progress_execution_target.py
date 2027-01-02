# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mutation progress comments follow the folder executor named in the submission result."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.domain.formatters.artifacts import (
    mutation_progress_comment,
    mutation_terminal_comment,
    pipeline_failure_comment,
)
from src.platform.aws import engine, run_registry
from src.platform.aws.run_registry.keys import folder_submission_sk, run_meta_sk, run_pk
from src.services.run_folder import notify, poll_done, publish_mutation_progress
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub

_RUN = "1787000000000.lambda0001"
_ACCOUNT = "123456789012"
_BUILD = "openci-tf-worker:11111111-2222-3333-4444-555555555555"
_FOLDERS = ["infra/a", "infra/b"]
_FUTURE = 4_000_000_000


def test_lambda_progress_comment_never_mentions_codebuild_or_stop_build() -> None:
    body = mutation_progress_comment(
        action="apply",
        folder="terraform/network",
        account_id=_ACCOUNT,
        number=1,
        count=1,
        finished=[],
        console_url="https://example.test/states",
        codebuild_url=None,
        execution_target="lambda",
    )

    assert "sent to Lambda, no result yet" in body
    assert "CodeBuild" not in body
    assert "An active apply cannot be stopped." in body
    assert "Open the CodeBuild job" not in body


def test_codebuild_progress_single_folder_offers_build_stop() -> None:
    body = mutation_progress_comment(
        action="apply",
        folder="terraform/network",
        account_id=_ACCOUNT,
        number=1,
        count=1,
        finished=[],
        console_url="https://example.test/states",
        codebuild_url="https://example.test/codebuild",
        execution_target="codebuild",
    )

    assert "sent to CodeBuild, no result yet" in body
    assert "Open the CodeBuild job below to stop the folder that is running." in body
    assert "cannot be stopped" not in body


@pytest.mark.parametrize(
    ("action", "state", "target", "codebuild_url"),
    [
        ("apply", "succeeded", "lambda", None),
        ("destroy", "succeeded", "lambda", None),
        ("apply", "failed", "lambda", None),
        ("destroy", "unknown", "lambda", None),
        ("apply", "succeeded", "codebuild", "https://example.test/codebuild"),
        ("destroy", "succeeded", "codebuild", "https://example.test/codebuild"),
    ],
)
def test_terminal_executor_wording_matches_action_state_and_target(
    action: str, state: str, target: str, codebuild_url: str | None
) -> None:
    body = mutation_terminal_comment(
        action=action,
        folder="infra/vpc",
        account_id=_ACCOUNT,
        commit_hash="a" * 40,
        succeeded=state == "succeeded",
        state=state,
        pinned_plan_artifact="plan.tfplan",
        console_url="https://example.test/states",
        codebuild_url=codebuild_url,
        codebuild_account_id=_ACCOUNT,
        plan_show_text=None,
        plan_show_pointer=None,
        execution_target=target,
    )

    assert "cannot be stopped" not in body
    if target == "lambda":
        assert "CodeBuild" not in body
        assert f"This {action} ran on Lambda." in body
        if state == "unknown":
            assert "No result was recorded" in body
    else:
        assert "CodeBuild job" in body


def test_lambda_terminal_succeeded_never_uses_apply_only_stop_phrase_for_destroy() -> None:
    body = mutation_terminal_comment(
        action="destroy",
        folder="infra/vpc",
        account_id=_ACCOUNT,
        commit_hash="a" * 40,
        succeeded=True,
        pinned_plan_artifact="destroy.plan.tfplan",
        console_url="https://example.test/states",
        codebuild_url=None,
        codebuild_account_id=_ACCOUNT,
        plan_show_text=None,
        plan_show_pointer=None,
        execution_target="lambda",
    )

    assert "This destroy ran on Lambda." in body
    assert "apply" not in body.split("Details")[1].lower()


def test_lambda_stopped_folder_without_row_names_lambda_not_codebuild() -> None:
    body = pipeline_failure_comment(
        action="apply",
        failed_step="RunFoldersSequential",
        failure_label="RunFoldersSequential",
        folders=["infra/vpc"],
        rows=[],
        reason=None,
        console_url="https://example.test/states",
        submitted=frozenset({"infra/vpc"}),
        execution_target="lambda",
    )

    assert "was sent to Lambda, and no result was recorded" in body
    assert "CodeBuild" not in body


class _Table:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    def put(self, sk: str, **fields: Any) -> None:
        self.rows[run_pk(_RUN), sk] = {"pk": run_pk(_RUN), "sk": sk, "expire_ttl": _FUTURE, **fields}

    def update_item(self, **request: Any) -> dict[str, Any]:
        key = request["Key"]["pk"], request["Key"]["sk"]
        values = request["ExpressionAttributeValues"]
        row = self.rows[key]
        if row.get("execution_id") != values[":execution_id"] or row.get("status") != "accepted":
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        row["notification_status"] = values[":notification_status"]
        return {}


@pytest.fixture
def lambda_notify_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[_Table, FakeGitHub]:
    table = _Table()
    monkeypatch.setattr(run_registry._shared, "_table", lambda: table)
    for name, value in {
        "RUN_REGISTRY_TABLE_NAME": "registry",
        "AWS_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    monkeypatch.setattr(publish_mutation_progress, "get_github_token", lambda _path: "sample-token")
    monkeypatch.setattr(
        publish_mutation_progress,
        "get_run",
        lambda _run: {
            "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
            "sfn_execution_arn": f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf-apply:{_RUN}",
        },
    )
    monkeypatch.setattr(publish_mutation_progress, "get_folder_record", lambda *_: None)
    table.put(
        run_meta_sk(),
        notification_target={"type": "github_pr", "pr_number": PR_NUMBER},
        sfn_execution_arn=f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf-apply:{_RUN}",
    )
    table.put(
        folder_submission_sk("infra/b", 0),
        status="accepted",
        execution_id="exec-b",
        notification_status="pending",
    )
    github = FakeGitHub(monkeypatch, pat="sample-token")
    resolve = MagicMock(side_effect=AssertionError("lambda notify must not query CodeBuild"))
    monkeypatch.setattr(engine, "resolve_codebuild_build_id", resolve)
    return table, github


def test_notify_lambda_acceptance_skips_codebuild_lookup(lambda_notify_setup: tuple[_Table, FakeGitHub]) -> None:
    table, github = lambda_notify_setup
    event = {
        "run_id": _RUN,
        "repo_name": REPO,
        "folder": "infra/b",
        "action": "apply",
        "commit_hash": HEAD_SHA,
        "account_id": _ACCOUNT,
        "ssm_openci_tf_github_token": "/sample/token",
        "run_folders": _FOLDERS,
        "command_context": {"comment_body": "tf apply confirm <redacted>", "folder_number": 2, "folder_count": 2},
    }
    result: dict[str, object] = {
        "exec_id": "exec-b",
        "attempt": 0,
        "execution_target": "lambda",
    }

    assert notify._notify_after_acceptance(event=event, lane_mode="apply", result=result) == {
        "notification_status": "succeeded",
    }

    [body] = github.bodies("pat-owner")
    assert "sent to Lambda" in body
    assert "CodeBuild" not in body
    assert result.get("execution_target") == "lambda"
    assert "codebuild_build_id" not in result


def test_poll_done_lambda_does_not_resolve_codebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        engine,
        "resolve_codebuild_build_id",
        MagicMock(side_effect=AssertionError("poll_done must not query CodeBuild for lambda")),
    )
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(poll_done, "_load_done_marker", lambda *_args, **_kwargs: (None, None))

    payload = poll_done.handler(
        {
            "result": {
                "exec_id": "run.infra.0",
                "attempt": 0,
                "submitted_at": 1_700_000_000.0,
                "execution_target": "lambda",
            },
            "deadline_at": "2099-01-01T00:00:00Z",
        },
        None,
    )

    assert payload["probe_status"] == "pending"
    assert "codebuild_build_id" not in payload


@pytest.mark.skipif(not os.environ.get("OPENCI_TF_LAYOUT_SAMPLES"), reason="sample export disabled")
def test_write_mutation_progress_sample_markdown() -> None:
    """Write synthetic bodies for manual review. Enable with OPENCI_TF_LAYOUT_SAMPLES=<dir>."""
    root = Path(os.environ["OPENCI_TF_LAYOUT_SAMPLES"])
    root.mkdir(parents=True, exist_ok=True)
    samples = {
        "apply-lambda-progress.md": mutation_progress_comment(
            action="apply",
            folder="network",
            account_id=_ACCOUNT,
            number=1,
            count=1,
            finished=[],
            console_url="https://example.test/states",
            codebuild_url=None,
            execution_target="lambda",
        ),
        "destroy-lambda-progress.md": mutation_progress_comment(
            action="destroy",
            folder="network",
            account_id=_ACCOUNT,
            number=1,
            count=1,
            finished=[],
            console_url="https://example.test/states",
            codebuild_url=None,
            execution_target="lambda",
        ),
        "apply-codebuild-progress.md": mutation_progress_comment(
            action="apply",
            folder="network",
            account_id=_ACCOUNT,
            number=1,
            count=1,
            finished=[],
            console_url="https://example.test/states",
            codebuild_url="https://example.test/codebuild",
            execution_target="codebuild",
        ),
        "destroy-codebuild-progress.md": mutation_progress_comment(
            action="destroy",
            folder="network",
            account_id=_ACCOUNT,
            number=1,
            count=1,
            finished=[],
            console_url="https://example.test/states",
            codebuild_url="https://example.test/codebuild",
            execution_target="codebuild",
        ),
        "lambda-uncertain-stopped.md": pipeline_failure_comment(
            action="apply",
            failed_step="RunFoldersSequential",
            failure_label="RunFoldersSequential",
            folders=["network"],
            rows=[],
            reason=None,
            console_url="https://example.test/states",
            submitted=frozenset({"network"}),
            execution_target="lambda",
        ),
    }
    for name, body in samples.items():
        (root / name).write_text(body + "\n", encoding="utf-8")
    assert "An active apply cannot be stopped." in samples["apply-lambda-progress.md"]
    assert "An active destroy cannot be stopped." in samples["destroy-lambda-progress.md"]
    assert "Open the CodeBuild job below" in samples["apply-codebuild-progress.md"]
    assert "Open the CodeBuild job below" in samples["destroy-codebuild-progress.md"]
    for name in ("apply-lambda-progress.md", "destroy-lambda-progress.md"):
        assert "CodeBuild" not in samples[name]