# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""CodeBuild links must identify the hub account required by the AWS console."""

from __future__ import annotations

from src.domain.formatters.artifacts import mutation_progress_comment, mutation_terminal_comment
from src.services.run_folder import publish_mutation_progress
from tests.helpers.comment_client import CommentClient


def test_mutation_progress_labels_codebuild_hub_account() -> None:
    body = mutation_progress_comment(
        action="apply",
        folder="infra/ec2",
        account_id="REPLACE_SECONDARY_ACCOUNT",
        number=1,
        count=1,
        finished=[],
        console_url="https://example.test/states",
        codebuild_url="https://example.test/codebuild",
        codebuild_account_id="REPLACE_MAIN_ACCOUNT",
    )

    assert "hub account `REPLACE_MAIN_ACCOUNT`" in body
    assert "Switch the AWS console to this account first." in body
    assert "in account `REPLACE_SECONDARY_ACCOUNT`" in body


def test_codebuild_progress_keeps_placeholder_command_context(monkeypatch) -> None:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    run_id = "run-1"
    repo_name = "org/repo"
    client = CommentClient()
    captured = client.posted
    monkeypatch.setattr(publish_mutation_progress, "get_folder_record", lambda *_: None)

    monkeypatch.setattr(
        publish_mutation_progress,
        "get_run",
        lambda _run_id: {
            "notification_target": {"type": "github_pr", "pr_number": 7},
            "sfn_execution_arn": "arn:aws:states:us-east-1:123456789012:execution:openci-tf:run",
        },
    )
    monkeypatch.setattr(publish_mutation_progress, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(publish_mutation_progress, "GitHubClient", lambda _token: client)

    result = publish_mutation_progress.publish_codebuild_link(
        run_id=run_id,
        repo_name=repo_name,
        folder="infra/ec2",
        action="apply",
        commit_hash="a" * 40,
        codebuild_project="openci-tf-worker",
        codebuild_build_id="openci-tf-worker:11111111-2222-3333-4444-555555555555",
        ssm_github_token_path="/openci-tf/clone-token/test",
        command_context={
            "comment_id": 55,
            "comment_body": "tf apply confirm <redacted>",
            "requested_comment_id": 10,
            "requested_comment_body": "tf apply infra/ec2",
            "intent_comment_id": 11,
        },
    )

    assert result["updated"] is True
    assert "<summary>Run details and files</summary>" in captured[0]
    assert "- [Requested comment](https://github.com/org/repo/pull/7#issuecomment-10)" in captured[0]
    assert captured[0].startswith("## ⏳ Applying `infra/ec2`\n")


def test_codebuild_progress_bounds_large_command_context(monkeypatch) -> None:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    client = CommentClient()
    captured = client.posted
    monkeypatch.setattr(publish_mutation_progress, "get_folder_record", lambda *_: None)

    monkeypatch.setattr(
        publish_mutation_progress,
        "get_run",
        lambda _run_id: {
            "notification_target": {"type": "github_pr", "pr_number": 7},
            "sfn_execution_arn": "arn:aws:states:us-east-1:123456789012:execution:openci-tf:run",
        },
    )
    monkeypatch.setattr(publish_mutation_progress, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(publish_mutation_progress, "GitHubClient", lambda _token: client)
    huge_command = "tf " + (" " * 65_520) + "apply a"

    result = publish_mutation_progress.publish_codebuild_link(
        run_id="run-1",
        repo_name="org/repo",
        folder="a",
        action="apply",
        commit_hash="a" * 40,
        codebuild_project="openci-tf-worker",
        codebuild_build_id="openci-tf-worker:11111111-2222-3333-4444-555555555555",
        ssm_github_token_path="/openci-tf/clone-token/test",
        command_context={"comment_id": 55, "comment_body": huge_command},
    )

    assert result["updated"] is True
    assert len(captured[0]) <= 65_536
    assert "<summary>Run details and files</summary>" in captured[0]
    assert "Confirmation command:" in captured[0]


def test_mutation_terminal_labels_codebuild_hub_account() -> None:
    body = mutation_terminal_comment(
        action="apply",
        folder="infra/ec2",
        account_id="REPLACE_SECONDARY_ACCOUNT",
        commit_hash="a" * 40,
        succeeded=True,
        pinned_plan_artifact="plan.tfplan",
        console_url="https://example.test/states",
        codebuild_url="https://example.test/codebuild",
        codebuild_account_id="REPLACE_MAIN_ACCOUNT",
        plan_show_text=None,
        plan_show_pointer=None,
        execution_target="codebuild",
    )

    assert "hub account `REPLACE_MAIN_ACCOUNT`" in body
    assert "Switch the AWS console to this account first." in body
    assert "This apply ran on Lambda." not in body
    assert "cannot be stopped" not in body


def test_mutation_terminal_infers_codebuild_from_recorded_build_link() -> None:
    """Older records may omit execution_target while still recording the build URL."""
    body = mutation_terminal_comment(
        action="destroy",
        folder="infra/ec2",
        account_id="REPLACE_SECONDARY_ACCOUNT",
        commit_hash="a" * 40,
        succeeded=True,
        pinned_plan_artifact="destroy.plan.tfplan",
        console_url="https://example.test/states",
        codebuild_url="https://example.test/codebuild",
        codebuild_account_id="REPLACE_MAIN_ACCOUNT",
        plan_show_text=None,
        plan_show_pointer=None,
    )

    assert "hub account `REPLACE_MAIN_ACCOUNT`" in body
    assert "This destroy ran on Lambda." not in body
