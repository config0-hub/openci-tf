# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Create apply/destroy intent tokens from webhook or API ingress."""
from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any

from src.core.errors import ConfigResolutionError, ConfigValidationError
from src.core.models import FolderConfig, RepoSettings
from src.domain.accounts.target_session import resolve_effective_state_location
from src.domain.config.folder_discovery import ConfiguredFolders
from src.domain.config.outer_state import resolve_outer_state
from src.domain.config.pipeline import (
    Pipeline,
    canonical_pipeline_sha256,
    checkpoint_count,
    load_pipeline,
)
from src.domain.intent.gates import evaluate_intent_gates, folders_for_pipeline_mutation_gate
from src.domain.intent.models import IntentGateFailure, IntentRecord
from src.domain.intent.plan_lookup import CheckedPlans, load_checked_plans
from src.platform.aws.dynamo import get_repo_settings
from src.platform.git.clone import cleanup_clone, resolve_rules, shallow_clone
from src.platform.git.origin import validate_clone_source
from src.platform.github.client import GitHubClient
from src.platform.aws.run_registry import (
    RunRegistryError,
    find_latest_successful_pipeline_checkpoint,
)
from src.services.intent.registry import IntentRegistryError, put_intent


class IntentCreationError(RuntimeError):
    pass


@contextmanager
def _intent_clone(settings: RepoSettings, commit_hash: str, token: str) -> Iterator[str]:
    """Clone the repository at one commit and remove the clone afterwards."""
    validated_url = validate_clone_source(settings.git_url, settings.repo_name)
    clone_dir = shallow_clone(validated_url, repo_name=settings.repo_name, commit_hash=commit_hash, token=token)
    try:
        yield clone_dir
    finally:
        cleanup_clone(clone_dir)


def _folder_configs_for_intent(
    *,
    settings: RepoSettings,
    commit_hash: str,
    token: str,
    folders: list[str],
) -> dict[str, FolderConfig]:
    with _intent_clone(settings, commit_hash, token) as clone_dir:
        return _folder_configs_from_clone(
            clone_dir,
            settings=settings,
            folders=folders,
            configured=ConfiguredFolders(Path(clone_dir)),
        )


def _folder_configs_from_clone(
    clone_dir: str,
    *,
    settings: RepoSettings,
    folders: list[str],
    configured: ConfiguredFolders,
) -> dict[str, FolderConfig]:
    paths = configured.paths
    missing = [folder for folder in folders if folder not in paths]
    if missing:
        raise IntentCreationError(f"unknown folder: {', '.join(missing)}")
    resolved = resolve_outer_state(
        clone_dir, folders, settings.upstream_urls, "plan", configured=configured
    )
    raw_configs = resolved["folder_configs"]
    return {folder: FolderConfig(**raw) for folder, raw in raw_configs.items()}


def _pipeline_for_intent(
    *,
    settings: RepoSettings,
    commit_hash: str,
    token: str,
    pipeline_name: str,
) -> tuple[Pipeline, dict[str, FolderConfig], str]:
    with _intent_clone(settings, commit_hash, token) as clone_dir:
        configured = ConfiguredFolders(Path(clone_dir))
        try:
            pipeline = load_pipeline(Path(clone_dir), pipeline_name, configured=configured)
        except (ConfigResolutionError, ConfigValidationError) as error:
            raise IntentCreationError(str(error)) from error
        folders = [folder for step in pipeline.steps for folder in step.folders]
        folder_configs = _folder_configs_from_clone(
            clone_dir,
            settings=settings,
            folders=folders,
            configured=configured,
        )
        return pipeline, folder_configs, canonical_pipeline_sha256(pipeline)


@dataclass(frozen=True)
class ValidatedIntent:
    record: IntentRecord
    configs: dict[str, FolderConfig]


def check_intent(
    *,
    action: str,
    settings: RepoSettings,
    token: str,
    approval_client: GitHubClient,
    checked_plans: CheckedPlans | None,
    folders: list[str],
    pipeline_name: str | None,
    checkpoint_index: int | None,
    pr_number: int,
    commit_hash: str,
    confirming: IntentRecord | None = None,
) -> tuple[IntentGateFailure | None, ValidatedIntent | None]:
    """Validate the same scope at issuance and confirmation, without storing a token."""
    prior_checkpoint_completed_at = None
    if pipeline_name is None:
        folder_configs = _folder_configs_for_intent(
            settings=settings, commit_hash=commit_hash, token=token, folders=folders
        )
    else:
        if action not in {"apply", "destroy"}:
            return IntentGateFailure(f"unsupported pipeline mutation action: {action}"), None
        if checkpoint_index is None or checkpoint_index < 1:
            return IntentGateFailure("pipeline step must be an integer >= 1"), None
        pipeline, folder_configs, pipeline_hash = _pipeline_for_intent(
            settings=settings, commit_hash=commit_hash, token=token, pipeline_name=pipeline_name,
        )
        total_checkpoints = checkpoint_count(pipeline)
        if checkpoint_index > total_checkpoints:
            return IntentGateFailure(
                f"pipeline {pipeline.name} step {checkpoint_index} is out of range; step_count={total_checkpoints}"
            ), None
        if confirming and confirming.pipeline_sha256 != pipeline_hash:
            return IntentGateFailure("Pipeline changed. Run a fresh plan."), None
        if checkpoint_index > 1:
            prior_checkpoint = checkpoint_index - 1
            try:
                prior = find_latest_successful_pipeline_checkpoint(
                    trigger_id=settings.trigger_id,
                    repo_name=settings.repo_name,
                    pipeline=pipeline.name,
                    action=action,
                    step_index=prior_checkpoint,
                    pr_number=pr_number,
                    commit_hash=commit_hash,
                    pipeline_sha256=pipeline_hash,
                )
            except RunRegistryError as error:
                raise IntentCreationError(str(error)) from error
            if prior is not None and prior.get("pipeline_sha256") != pipeline_hash:
                return IntentGateFailure(
                    f"pipeline {pipeline.name} changed since step {prior_checkpoint} was "
                    f"{'applied' if action == 'apply' else 'destroyed'}; restart from step 1"
                ), None
            prior_run_id = (prior or {}).get("run_id")
            completed_at = (prior or {}).get("pipeline_checkpoint_completed_at")
            if (not isinstance(prior_run_id, str) or not prior_run_id
                    or type(completed_at) is not int or completed_at < 0):
                return IntentGateFailure(
                    f"pipeline {pipeline.name} step {checkpoint_index} requires a completed "
                    f"{action} of step {prior_checkpoint} first"
                ), None
            prior_checkpoint_completed_at = completed_at
        folders = folders_for_pipeline_mutation_gate(
            pipeline, checkpoint_index, reverse=action == "destroy"
        )
    result = evaluate_intent_gates(
        pipeline=pipeline_name,
        checked_plans=checked_plans,
        action=action,
        folders=folders,
        folder_configs=folder_configs,
        settings=settings,
        pr_number=pr_number,
        commit_hash=commit_hash,
        approval_client=approval_client,
        prior_checkpoint_completed_at=prior_checkpoint_completed_at,
        confirming=confirming,
    )
    if not result.ok or result.record is None:
        return result.failures[0] if result.failures else IntentGateFailure("intent gate failed"), None
    record = result.record
    if pipeline_name is not None:
        record = replace(
            record, folders=record.folders[:1], folder_pins=record.folder_pins[:1],
            pipeline=pipeline_name, step_index=checkpoint_index,
            step_count=total_checkpoints, pipeline_sha256=pipeline_hash,
        )
    return None, ValidatedIntent(record, folder_configs)


def create_intent(
    *,
    action: str,
    folders: list[str],
    trigger_id: str,
    pr_number: int,
    commit_hash: str,
    pipeline: str | None = None,
    pipeline_step: int | None = None,
    requested_comment_id: int | None = None,
    requested_comment_body: str | None = None,
    requested_by: str | None = None,
    github: Callable[[str], tuple[str, GitHubClient]],
) -> tuple[IntentGateFailure | None, dict[str, Any] | None]:
    """Check the gates and store an intent. ``github`` maps a token path to the token and its client."""
    settings = get_repo_settings(trigger_id, with_webhook_secret=False)
    token, approval_client = github(settings.ssm_openci_tf_github_token)
    try:
        _, tree = resolve_rules(settings.git_url, repo_name=settings.repo_name, token=token)
        checked_plans = load_checked_plans(
            trigger_id=trigger_id, repo_name=settings.repo_name, pr_number=pr_number, rules_tree=tree,
        )
    except (ValueError, RuntimeError, TimeoutExpired) as error:
        raise IntentCreationError("Could not verify the current repository rules or plan history. Run a fresh plan.") from error
    failure, validated = check_intent(
        action=action, settings=settings, token=token, approval_client=approval_client,
        checked_plans=checked_plans, folders=folders, pipeline_name=pipeline,
        checkpoint_index=1 if pipeline_step is None else pipeline_step,
        pr_number=pr_number, commit_hash=commit_hash,
    )
    if failure or validated is None:
        return failure, None
    record = replace(
        validated.record,
        requested_comment_id=requested_comment_id,
        requested_comment_body=requested_comment_body,
        requested_by=requested_by,
    )
    # The outer Lambda receives <project>-settings, while the execution Lambda
    # receives the same deployment prefix directly as PROJECT_NAME.
    project = os.environ.get("PROJECT_NAME") or os.environ.get(
        "SETTINGS_TABLE_NAME", "openci-tf-settings"
    ).removesuffix("-settings")
    locations = {}
    for pin in record.folder_pins:
        config = validated.configs[pin.folder]
        bucket, key = resolve_effective_state_location(
            account_id=pin.account_id, repo_name=settings.repo_name, folder=pin.folder,
            project_name=project, state_bucket=config.state_bucket, state_key=config.state_key,
        )
        locations[pin.folder] = f"s3://{bucket}/{key}"
    try:
        put_intent(record)
    except IntentRegistryError as error:
        raise IntentCreationError(str(error)) from error
    # Presentation only. Neither the registry nor execution receives this field.
    return None, {**record.to_dict(), "state_locations": locations}
