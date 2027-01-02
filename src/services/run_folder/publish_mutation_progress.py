# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Update mutation in-progress PR comments with CodeBuild links."""

from __future__ import annotations

import os
from typing import Any

from src.domain.formatters.console_urls import (
    codebuild_build_url,
    step_functions_execution_url,
)
from src.core.mutation_execution_target import normalize_mutation_execution_target
from src.domain.formatters.artifacts import (
    metadata_section,
    mutation_progress_comment,
    prominent_command_header,
    run_details,
    split_run_details,
)
from src.platform.aws.run_registry import get_folder_record, get_run
from src.platform.aws.ssm import get_github_token
from src.platform.github.client import GitHubClient, comment_url
from src.services.mutation_comment import MutationComment


def _notification_pr(notification_target: object) -> tuple[str, int] | None:
    if not isinstance(notification_target, dict):
        return None
    if notification_target.get("type") != "github_pr":
        return None
    pr_number = notification_target.get("pr_number")
    if not isinstance(pr_number, int) or pr_number < 1:
        return None
    return "github_pr", pr_number


def _int_field(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_field(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _progress_body_with_command_context(
    *,
    body: str,
    command_context: dict[str, Any],
    repo_name: str,
    pr_number: int,
    action: str,
    run_id: str,
    commit_hash: str,
) -> str:
    """Put the command under the progress, and the links of the run in the closing disclosure."""

    def link(key: str) -> str | None:
        comment_id = _int_field(command_context.get(key))
        return None if comment_id is None else comment_url(repo_name, pr_number, comment_id)

    confirmation = _str_field(command_context.get("comment_body"))
    requested = _str_field(command_context.get("requested_comment_body"))
    header = prominent_command_header(
        action=action, comment_body=confirmation, requested_comment_body=requested, commit_hash=commit_hash
    )
    metadata = metadata_section(
        action=action,
        requested_comment_link=link("requested_comment_id"),
        confirmation_comment_body=confirmation,
        confirmation_comment_link=link("comment_id"),
        run_id=run_id,
    )
    visible, details = split_run_details(body)
    _, metadata_lines = split_run_details(metadata)
    return "\n\n".join([visible, header, run_details(details, metadata_lines)])


def _run_order(run_folders: object, folder: str, number: int, count: int) -> list[str]:
    """Return the folders of the run in their order, or nothing when they do not fit this folder.

    An execution that started before an upgrade does not pass them.
    """
    if not isinstance(run_folders, list) or not all(isinstance(name, str) and name for name in run_folders):
        return []
    fits = len(run_folders) == count and run_folders[number - 1 : number] == [folder]
    return run_folders if fits else []


def _finished_folders(run_id: str, earlier: list[str]) -> list[dict[str, Any]]:
    """Return what the earlier folders of this run recorded, one read for each.

    This Lambda may read single registry rows and may not query them. A row that is gone stays unknown.
    """
    return [get_folder_record(run_id, folder) or {"folder": folder} for folder in earlier]


def _mutation_progress_context(
    *,
    run_id: str,
    folder: str,
    command_context: dict[str, Any] | None,
    run_folders: object,
) -> tuple[dict[str, Any], dict[str, Any] | None, int, int, list[str], str | None, str]:
    """Load run metadata and derive folder order for one in-flight mutation comment."""
    run = get_run(run_id)
    if run is None:
        return {}, None, 1, 1, [], None, "run not found"
    notification = run.get("notification_target")
    pr_info = _notification_pr(notification)
    if pr_info is None:
        return run, None, 1, 1, [], None, "not a github_pr notification"
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    console_url = None
    stored = run.get("sfn_execution_arn")
    if isinstance(stored, str) and stored:
        console_url = step_functions_execution_url(stored, region=region)
    if not console_url:
        return run, pr_info, 1, 1, [], None, "missing outer execution ARN"
    context = command_context or {}
    number = _int_field(context.get("folder_number")) or 1
    count = _int_field(context.get("folder_count")) or 1
    order = _run_order(run_folders, folder, number, count)
    return run, pr_info, number, count, order, console_url, ""


def _publish_progress_comment(
    *,
    run_id: str,
    repo_name: str,
    folder: str,
    action: str,
    commit_hash: str,
    ssm_github_token_path: str,
    account_id: str,
    command_context: dict[str, Any] | None,
    run_folders: object,
    execution_target: str,
    codebuild_url: str | None,
) -> dict[str, Any]:
    run, pr_info, number, count, order, console_url, reason = _mutation_progress_context(
        run_id=run_id,
        folder=folder,
        command_context=command_context,
        run_folders=run_folders,
    )
    if pr_info is None:
        return {"updated": False, "reason": reason or "progress notification was not applicable"}
    _, pr_number = pr_info
    context = command_context or {}
    body = mutation_progress_comment(
        action=action,
        folder=folder,
        account_id=account_id,
        number=number,
        count=count,
        finished=_finished_folders(run_id, order[: number - 1]),
        console_url=console_url,
        codebuild_url=codebuild_url,
        codebuild_account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        next_folder=next(iter(order[number:]), None),
        next_wait=_int_field(context.get("next_grace_seconds")),
        execution_target=execution_target,
    )
    body = _progress_body_with_command_context(
        body=body,
        command_context=context,
        repo_name=repo_name,
        pr_number=pr_number,
        action=action,
        run_id=run_id,
        commit_hash=commit_hash,
    )
    client = GitHubClient(get_github_token(ssm_github_token_path))
    MutationComment(
        client, repo_name, pr_number, run_id, _int_field(context.get("intent_comment_id"))
    ).show_progress(body)
    response: dict[str, Any] = {"updated": True}
    if codebuild_url is not None:
        response["codebuild_url"] = codebuild_url
    return response


def publish_lambda_progress(
    *,
    run_id: str,
    repo_name: str,
    folder: str,
    action: str,
    commit_hash: str,
    ssm_github_token_path: str,
    account_id: str = "",
    command_context: dict[str, Any] | None = None,
    run_folders: object = None,
) -> dict[str, Any]:
    """Show in the comment that Lambda accepted this folder. A repeated call changes nothing."""
    return _publish_progress_comment(
        run_id=run_id,
        repo_name=repo_name,
        folder=folder,
        action=action,
        commit_hash=commit_hash,
        ssm_github_token_path=ssm_github_token_path,
        account_id=account_id,
        command_context=command_context,
        run_folders=run_folders,
        execution_target="lambda",
        codebuild_url=None,
    )


def publish_codebuild_link(
    *,
    run_id: str,
    repo_name: str,
    folder: str,
    action: str,
    commit_hash: str,
    codebuild_project: str,
    codebuild_build_id: str,
    ssm_github_token_path: str,
    account_id: str = "",
    command_context: dict[str, Any] | None = None,
    run_folders: object = None,
) -> dict[str, Any]:
    """Show in the comment of the run that CodeBuild has this folder. A repeated call changes nothing."""
    from src.domain.formatters.console_urls import is_valid_codebuild_build_id

    if not is_valid_codebuild_build_id(codebuild_build_id):
        return {"updated": False, "reason": "invalid codebuild build id"}
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "us-east-1"
    )
    codebuild_url = codebuild_build_url(
        codebuild_project,
        codebuild_build_id,
        region=region,
        account_id=os.environ.get("ENGINE_CODEBUILD_ACCOUNT_ID") or None,
        identity_center_start_url=os.environ.get("AWS_CONSOLE_START_URL") or None,
        identity_center_role_name=os.environ.get("AWS_CONSOLE_ROLE_NAME") or None,
    )
    return _publish_progress_comment(
        run_id=run_id,
        repo_name=repo_name,
        folder=folder,
        action=action,
        commit_hash=commit_hash,
        ssm_github_token_path=ssm_github_token_path,
        account_id=account_id,
        command_context=command_context,
        run_folders=run_folders,
        execution_target="codebuild",
        codebuild_url=codebuild_url,
    )


def publish_mutation_progress(
    *,
    run_id: str,
    repo_name: str,
    folder: str,
    action: str,
    commit_hash: str,
    ssm_github_token_path: str,
    account_id: str = "",
    command_context: dict[str, Any] | None = None,
    run_folders: object = None,
    execution_target: str = "codebuild",
    codebuild_project: str = "",
    codebuild_build_id: str | None = None,
) -> dict[str, Any]:
    """Update the mutation comment for the folder executor named in the submission result."""
    target = normalize_mutation_execution_target(execution_target)
    if target == "lambda":
        return publish_lambda_progress(
            run_id=run_id,
            repo_name=repo_name,
            folder=folder,
            action=action,
            commit_hash=commit_hash,
            ssm_github_token_path=ssm_github_token_path,
            account_id=account_id,
            command_context=command_context,
            run_folders=run_folders,
        )
    if not codebuild_project or not codebuild_build_id:
        return {"updated": False, "reason": "CodeBuild build id is not available yet"}
    return publish_codebuild_link(
        run_id=run_id,
        repo_name=repo_name,
        folder=folder,
        action=action,
        commit_hash=commit_hash,
        codebuild_project=codebuild_project,
        codebuild_build_id=codebuild_build_id,
        ssm_github_token_path=ssm_github_token_path,
        account_id=account_id,
        command_context=command_context,
        run_folders=run_folders,
    )
