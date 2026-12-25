# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Create apply/destroy intent tokens from webhook or API ingress."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any

from src.core.errors import ConfigResolutionError, ConfigValidationError
from src.core.models import FolderConfig, RepoSettings
from src.domain.config.folder_discovery import ConfiguredFolders
from src.domain.config.outer_state import resolve_outer_state
from src.domain.config.pipeline import (
    Pipeline,
    canonical_pipeline_sha256,
    checkpoint_count,
    folder_at_checkpoint,
    load_pipeline,
)
from src.domain.intent.gates import (
    PlanLookupKey,
    evaluate_intent_gates,
    folders_for_pipeline_mutation_gate,
)
from src.domain.intent.models import IntentGateFailure
from src.domain.intent.plan_lookup import CheckedPlans, PlanLookupResult, load_checked_plans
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


def _create_pipeline_mutation_intent(
    *,
    action: str,
    settings: RepoSettings,
    token: str,
    approval_client: GitHubClient,
    checked_plans: CheckedPlans | None,
    pipeline_name: str,
    checkpoint_index: int,
    pr_number: int,
    commit_hash: str,
    requested_comment_id: int | None = None,
    requested_comment_body: str | None = None,
) -> tuple[IntentGateFailure | None, dict[str, Any] | None]:
    if action not in {"apply", "destroy"}:
        return IntentGateFailure(f"unsupported pipeline mutation action: {action}"), None
    if checkpoint_index < 1:
        return IntentGateFailure("pipeline step must be an integer >= 1"), None
    reverse = action == "destroy"
    pipeline, folder_configs, pipeline_hash = _pipeline_for_intent(
        settings=settings,
        commit_hash=commit_hash,
        token=token,
        pipeline_name=pipeline_name,
    )
    total_checkpoints = checkpoint_count(pipeline)
    if checkpoint_index > total_checkpoints:
        return (
            IntentGateFailure(
                f"pipeline {pipeline.name} step {checkpoint_index} is out of range; step_count={total_checkpoints}"
            ),
            None,
        )
    prior_checkpoint_completed_at: int | None = None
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
        if prior is None:
            return (
                IntentGateFailure(
                    f"pipeline {pipeline.name} step {checkpoint_index} requires a completed "
                    f"{action} of step {prior_checkpoint} first"
                ),
                None,
            )
        if prior.get("pipeline_sha256") != pipeline_hash:
            return (
                IntentGateFailure(
                    f"pipeline {pipeline.name} changed since step {prior_checkpoint} was "
                    f"{'applied' if action == 'apply' else 'destroyed'}; restart from step 1"
                ),
                None,
            )
        prior_run_id = prior.get("run_id")
        if not isinstance(prior_run_id, str) or not prior_run_id:
            return (
                IntentGateFailure(
                    f"pipeline {pipeline.name} step {checkpoint_index} requires a completed "
                    f"{action} of step {prior_checkpoint} first"
                ),
                None,
            )
        completed_at = prior.get("pipeline_checkpoint_completed_at")
        if type(completed_at) is not int or completed_at < 0:
            return (
                IntentGateFailure(
                    f"pipeline {pipeline.name} step {checkpoint_index} requires a completed "
                    f"{action} of step {prior_checkpoint} first"
                ),
                None,
            )
        prior_checkpoint_completed_at = completed_at
    gate_folders = folders_for_pipeline_mutation_gate(
        pipeline, checkpoint_index, reverse=reverse
    )
    plan_lookups: dict[PlanLookupKey, PlanLookupResult] = {}
    all_gates = evaluate_intent_gates(
        checked_plans=checked_plans,
        plan_lookups=plan_lookups,
        action=action,
        folders=gate_folders,
        folder_configs=folder_configs,
        settings=settings,
        pr_number=pr_number,
        commit_hash=commit_hash,
        approval_client=approval_client,
    )
    if not all_gates.ok:
        return all_gates.failures[0] if all_gates.failures else IntentGateFailure("intent gate failed"), None
    checkpoint_folder = folder_at_checkpoint(
        pipeline, checkpoint_index, reverse=reverse
    )
    checkpoint_gates = evaluate_intent_gates(
        checked_plans=checked_plans,
        plan_lookups=plan_lookups,
        action=action,
        folders=[checkpoint_folder],
        folder_configs=folder_configs,
        settings=settings,
        pr_number=pr_number,
        commit_hash=commit_hash,
        approval_client=approval_client,
        prior_checkpoint_completed_at=prior_checkpoint_completed_at,
    )
    if not checkpoint_gates.ok or checkpoint_gates.record is None:
        return (
            checkpoint_gates.failures[0]
            if checkpoint_gates.failures
            else IntentGateFailure("intent gate failed")
        ), None
    record = replace(
        checkpoint_gates.record,
        pipeline=pipeline.name,
        step_index=checkpoint_index,
        step_count=total_checkpoints,
        pipeline_sha256=pipeline_hash,
        requested_comment_id=requested_comment_id,
        requested_comment_body=requested_comment_body,
    )
    try:
        put_intent(record)
    except IntentRegistryError as error:
        raise IntentCreationError(str(error)) from error
    return None, record.to_dict()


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
    if pipeline is not None:
        return _create_pipeline_mutation_intent(
            action=action,
            settings=settings,
            token=token,
            approval_client=approval_client,
            checked_plans=checked_plans,
            pipeline_name=pipeline,
            checkpoint_index=1 if pipeline_step is None else pipeline_step,
            pr_number=pr_number,
            commit_hash=commit_hash,
            requested_comment_id=requested_comment_id,
            requested_comment_body=requested_comment_body,
        )
    folder_configs = _folder_configs_for_intent(
        settings=settings, commit_hash=commit_hash, token=token, folders=folders
    )
    result = evaluate_intent_gates(
        checked_plans=checked_plans,
        action=action,
        folders=folders,
        folder_configs=folder_configs,
        settings=settings,
        pr_number=pr_number,
        commit_hash=commit_hash,
        approval_client=approval_client,
    )
    if not result.ok or result.record is None:
        return result.failures[0] if result.failures else IntentGateFailure("intent gate failed"), None
    record = replace(
        result.record,
        requested_comment_id=requested_comment_id,
        requested_comment_body=requested_comment_body,
    )
    try:
        put_intent(record)
    except IntentRegistryError as error:
        raise IntentCreationError(str(error)) from error
    return None, record.to_dict()
