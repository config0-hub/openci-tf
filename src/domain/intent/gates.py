# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Apply/destroy intent gate validation."""
from __future__ import annotations

import time
from functools import partial
from typing import Protocol

from requests import RequestException

from src.core.errors import ConfigValidationError
from src.core.models import FolderConfig, RepoSettings
from src.domain.command.grammar import pipeline_plan_command
from src.domain.config.pipeline import Pipeline
from src.domain.accounts.aliases import AccountAlias, load_account_alias
from src.domain.accounts.binding import account_binding_from_alias
from src.domain.formatters.artifacts import missing_plan_text
from src.domain.intent.models import (
    FolderPlanPin,
    IntentGateFailure,
    IntentGateResult,
    IntentRecord,
)
from src.domain.intent.plan_lookup import CheckedPlans, find_newest_fresh_plan_run, find_pinned_plan_run
from src.domain.intent.token import mint_intent_id, mint_token


class _ApprovalClient(Protocol):
    def pr_has_approved_review(self, repo: str, pr_number: int, commit_hash: str) -> bool:
        ...


def folders_for_pipeline_mutation_gate(
    pipeline: Pipeline,
    checkpoint_index: int,
    *,
    reverse: bool = False,
) -> list[str]:
    """Return folders checked by the preliminary gate before creating a pipeline intent."""
    if checkpoint_index < 1:
        raise ValueError("checkpoint_index must be an integer >= 1")
    all_folders: list[str] = []
    for step in pipeline.steps:
        all_folders.extend(step.folders)
    if reverse:
        all_folders = list(reversed(all_folders))
    if checkpoint_index == 1:
        return all_folders
    return all_folders[checkpoint_index - 1 :]


def _folder_config_allows(action: str, config: FolderConfig) -> bool:
    if action == "apply":
        return config.apply.allow is True
    if action == "destroy":
        return config.destroy.allow is True
    raise ValueError(f"unsupported intent action: {action}")


def disabled_gates(action: str, folder: str, config: FolderConfig, account: AccountAlias) -> dict[str, str]:
    """Name each setting that refuses this action on every plan of the folder, with the text of the refusal."""
    refused = {}
    if not account.enable_apply:
        refused["account_disabled"] = f"apply/destroy not enabled for account {config.account_alias} ({account.account_id})"
    elif not account.poweruser_role_name:
        refused["account_role_missing"] = (
            f"Register poweruser_role_name for account {config.account_alias} "
            f"({account.account_id}) before requesting tf {action}."
        )
    if not _folder_config_allows(action, config):
        refused["folder_not_allowed"] = f"folder {folder!r} does not declare {action}.allow: true in .openci_tf/config.yaml"
    return refused


def _plan_after_prior_checkpoint(
    *,
    plan_created_at: int,
    prior_checkpoint_completed_at: int | None,
) -> bool:
    if prior_checkpoint_completed_at is None:
        return True
    if type(prior_checkpoint_completed_at) is not int or prior_checkpoint_completed_at < 0:
        return False
    return plan_created_at > prior_checkpoint_completed_at


def evaluate_intent_gates(
    *,
    action: str,
    folders: list[str],
    folder_configs: dict[str, FolderConfig],
    settings: RepoSettings,
    pr_number: int,
    commit_hash: str,
    approval_client: _ApprovalClient | None = None,
    now: int | None = None,
    prior_checkpoint_completed_at: int | None = None,
    pipeline: str | None = None,
    checked_plans: CheckedPlans | None = None,
    confirming: IntentRecord | None = None,
) -> IntentGateResult:
    """Check the required folders before issuance and again before token consumption."""
    failures: list[IntentGateFailure] = []
    account_by_alias: dict[str, AccountAlias] = {}
    account_by_folder: dict[str, AccountAlias] = {}

    for folder in folders:
        config = folder_configs.get(folder)
        if config is None:
            failures.append(IntentGateFailure(f"folder {folder!r} has no .openci_tf/config.yaml", folder=folder))
            continue
        account = account_by_alias.get(config.account_alias)
        if account is None:
            try:
                account = load_account_alias(config.account_alias)
            except ConfigValidationError as exc:
                failures.append(
                    IntentGateFailure(
                        f"account alias {config.account_alias!r} is invalid or not registered: {exc}",
                        folder=folder,
                    )
                )
                continue
            account_by_alias[config.account_alias] = account
        account_by_folder[folder] = account
        failures += [
            IntentGateFailure(message, folder=folder)
            for message in disabled_gates(action, folder, config, account).values()
        ]

    if settings.require_approval:
        if approval_client is None:
            failures.append(IntentGateFailure("approval check unavailable"))
        else:
            try:
                approved = approval_client.pr_has_approved_review(settings.repo_name, pr_number, commit_hash)
            except (RequestException, ValueError):
                failures.append(IntentGateFailure("approval check unavailable"))
            else:
                if not approved:
                    failures.append(IntentGateFailure("pull request lacks an approved review on this commit"))

    if failures:
        return IntentGateResult(ok=False, failures=failures)

    replan = pipeline_plan_command(action, pipeline) if pipeline else None
    pins: list[FolderPlanPin] = []
    source_run_ids: set[str] = set()
    find_plan = (
        partial(find_pinned_plan_run, source_run_id=confirming.source_run_id)
        if confirming else find_newest_fresh_plan_run
    )
    for folder in folders:
        config = folder_configs[folder]
        account_id = account_by_folder[folder].account_id
        lookup = find_plan(
            trigger_id=settings.trigger_id,
            repo_name=settings.repo_name,
            pr_number=pr_number,
            folder=folder,
            mutation_action=action,
            commit_hash=commit_hash,
            account_id=account_id,
            expected_tf_runtime=config.tf_runtime,
            checked_plans=checked_plans,
        )
        if lookup.match is None:
            if confirming:
                failures.append(IntentGateFailure("Pinned plan is no longer valid. Run a fresh plan.", folder=folder))
                continue
            if replan:
                message = f"stale plan — re-run {replan}" if lookup.stale else f"no fresh plan — run {replan} first"
            else:
                # One run has to plan every requested folder.
                message = missing_plan_text(action, folders, stale=lookup.stale)
            failures.append(IntentGateFailure(message, folder=folder))
            continue
        match = lookup.match
        plan_run_id = str(match["run_id"])
        plan_created_at = match.get("created_at")
        if type(plan_created_at) is not int or plan_created_at <= 0:
            failures.append(
                IntentGateFailure(
                    "plan record is missing a valid creation timestamp",
                    folder=folder,
                )
            )
            continue
        if folder == folders[0] and not _plan_after_prior_checkpoint(
            plan_created_at=plan_created_at,
            prior_checkpoint_completed_at=prior_checkpoint_completed_at,
        ):
            message = "plan predates prior pipeline checkpoint — create a fresh plan"
            if replan:
                message += f" with {replan}"
            failures.append(IntentGateFailure(message, folder=folder))
            continue
        source_run_ids.add(plan_run_id)
        pins.append(
            FolderPlanPin(
                folder=folder,
                source_run_id=plan_run_id,
                plan_sha256=str(match["plan_sha256"]),
                plan_artifact_name=str(match["plan_artifact_name"]),
                account_id=account_id,
                tf_runtime=str(match["tf_runtime"]),
                account_binding=account_binding_from_alias(
                    account_by_folder[folder]
                ).to_dict(),
            )
        )

    if failures:
        return IntentGateResult(ok=False, failures=failures)

    if len(folders) > 1 and len(source_run_ids) != 1:
        message = "folders resolve to different source plan runs"
        if replan:
            message += f" — re-run {replan}"
        failures.append(IntentGateFailure(message))
        return IntentGateResult(ok=False, failures=failures)

    source_run_id = next(iter(source_run_ids)) if source_run_ids else ""
    if confirming:
        # Later pipeline folders must still qualify, but only this checkpoint executes.
        if tuple(pins[:1] if pipeline else pins) != confirming.folder_pins:
            return IntentGateResult(ok=False, failures=[IntentGateFailure(
                "Pinned plan or account binding changed. Run a fresh plan."
            )])
        return IntentGateResult(ok=True, record=confirming)
    current = int(time.time()) if now is None else now
    token = mint_token()
    record = IntentRecord(
        token=token,
        intent_id=mint_intent_id(),
        trigger_id=settings.trigger_id,
        pr_number=pr_number,
        action=action,
        source_run_id=source_run_id,
        folders=tuple(folders),
        commit_hash=commit_hash.lower(),
        folder_pins=tuple(pins),
        expires_at=current + 600,
        used=False,
    )
    return IntentGateResult(ok=True, record=record)


def evaluate_confirm_gates(
    *,
    record: IntentRecord,
    commit_hash: str,
    trigger_id: str,
    pr_number: int,
    repo_name: str,
    now: int | None = None,
) -> list[IntentGateFailure]:
    """Validate a confirm step against a loaded intent record."""
    failures: list[IntentGateFailure] = []
    current = int(time.time()) if now is None else now
    if record.used:
        failures.append(IntentGateFailure("confirmation token already used"))
    if current >= record.expires_at:
        failures.append(IntentGateFailure("confirmation token expired"))
    if record.trigger_id != trigger_id:
        failures.append(IntentGateFailure("confirmation token does not match this repository trigger"))
    if record.pr_number != pr_number:
        failures.append(IntentGateFailure("confirmation token does not match this pull request"))
    if commit_hash.lower() != record.commit_hash.lower():
        failures.append(IntentGateFailure("PR moved since plan — re-plan"))
    return failures
