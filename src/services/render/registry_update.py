# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run-registry terminal-status persistence for render."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from src.core.logging import get_logger
from src.domain.config.pipeline import Pipeline, Step, canonical_pipeline_sha256, checkpoint_count
from src.domain.engine.invocation_id import derive_run_id
from src.domain.formatters.unmerged_apply import UnmergedApply
from src.domain.run.outcome import is_config_failure
from src.platform.aws.run_registry.step_index import registry_step_index_from_state

logger = get_logger(__name__)


def _resolve_run_id(event: dict[str, Any]) -> str:
    run_id = event.get("run_id")
    if isinstance(run_id, str) and run_id:
        return run_id
    webhook = event.get("webhook_info")
    if isinstance(webhook, dict):
        return derive_run_id(webhook)
    raise ValueError("run_id is required for registry persistence")


_CHECKED_ACTIONS = frozenset({"plan", "report", "plan_destroy"})
_MUTATION_ACTIONS = frozenset({"apply", "destroy"})


def _load_folder_evidence(event: dict[str, Any], outcomes: list[dict[str, Any]], action: str) -> None:
    """Join checks and recorded results locally, never through a Map outcome or a repository file."""
    from src.platform.aws import run_registry

    review_only = _comment_fact(event, run_registry.get_run_review_only) if action in _CHECKED_ACTIONS else {}
    for outcome in outcomes:
        for name in ("checks", "apply_result", "failure_details", "busy", "review_only", "review_unread"):
            outcome.pop(name, None)
        if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
            continue
        if is_config_failure(outcome):
            outcome["error"] = _recorded_stop_reason(event) or outcome.get("error")
            if busy := _comment_fact(event, run_registry.get_run_busy_folder):
                outcome["busy"] = busy
            continue
        verified = bool(outcome.get("manifest_sha256"))
        failed = outcome.get("succeeded") is not True
        if review_only is None:
            outcome["review_unread"] = True
        elif outcome["folder"] in review_only:
            outcome["review_only"] = review_only[outcome["folder"]]
        # A success without a manifest digest has nothing that could match its row.
        if not verified and not failed:
            continue
        checks_required = verified and action in _CHECKED_ACTIONS
        try:
            winner = run_registry.get_folder_record(_resolve_run_id(event), outcome["folder"])
        except (BotoCoreError, ClientError) as error:
            if checks_required:
                raise
            # The result must still be posted and its lock released without the recorded details.
            logger.warning("folder evidence not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
            continue
        if not winner:
            continue
        same_attempt = (
            winner.get("execution_id") == outcome["execution_id"]
            and winner.get("attempt") == outcome.get("attempt", 0)
        )
        if checks_required and "checks" in winner:
            if not same_attempt or winner["manifest_sha256"] != outcome["manifest_sha256"]:
                raise ValueError("plan checks do not match the winning folder attempt")
            outcome["checks"] = winner["checks"]
        _attach_result(outcome, winner, verified=verified and same_attempt)
        if action in _MUTATION_ACTIONS:
            _attach_mutation_execution_target(_resolve_run_id(event), outcome, winner)


def _comment_fact(event: dict[str, Any], read: Callable[[str], dict[str, Any]]) -> dict[str, Any] | None:
    """Return what resolution recorded for the comment alone. None means that it is not readable.

    Empty means that there was nothing to record, or that an older release started the run.
    """
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return {}
    try:
        return read(_resolve_run_id(event))
    except (BotoCoreError, ClientError) as error:
        logger.warning("recorded fact of a run not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
        return None


def _attach_mutation_execution_target(
    run_id: str, outcome: dict[str, Any], winner: dict[str, Any]
) -> None:
    if outcome.get("execution_target") in {"lambda", "codebuild"}:
        return
    target = winner.get("execution_target")
    if target in {"lambda", "codebuild"}:
        outcome["execution_target"] = target
        return
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return
    from src.platform.aws.run_registry import RunRegistryError, get_folder_submission

    attempt_value = outcome.get("attempt", winner.get("attempt", 0))
    attempt = int(attempt_value) if type(attempt_value) is int else 0
    folder = str(outcome.get("folder") or winner.get("folder") or "")
    if not folder or winner.get("execution_id") != outcome.get("execution_id"):
        return
    try:
        submission = get_folder_submission(run_id, folder, attempt)
    except (BotoCoreError, ClientError, RunRegistryError) as error:
        logger.warning(
            "folder submission not read for execution target: %s",
            type(error).__name__,
            extra={"run_id": run_id, "folder": folder},
        )
        return
    if submission and submission.get("execution_id") == outcome.get("execution_id"):
        recorded = submission.get("execution_target")
        if recorded in {"lambda", "codebuild"}:
            outcome["execution_target"] = recorded
        else:
            build_id = submission.get("codebuild_build_id")
            if isinstance(build_id, str) and build_id.strip():
                outcome["execution_target"] = "codebuild"


def _attach_result(outcome: dict[str, Any], winner: dict[str, Any], *, verified: bool) -> None:
    """Copy the recorded result of the same attempt. It never turns a failure into a success."""
    if verified and winner.get("manifest_sha256") != outcome["manifest_sha256"]:
        return
    if verified and isinstance(winner.get("apply_result"), dict):
        outcome["apply_result"] = winner["apply_result"]
    if outcome.get("succeeded") is True:
        return
    row_status = winner.get("status")
    recorded = winner.get("outcome")
    if row_status == "unknown":
        if (
            outcome.get("status") == "infrastructure_error"
            and isinstance(recorded, dict)
            and recorded.get("error")
        ):
            outcome["error"] = recorded["error"]
        return
    if row_status != "failed":
        return
    for name in ("apply_result", "failure_details"):
        if isinstance(winner.get(name), dict):
            outcome[name] = winner[name]
    # A failed child reaches the outer run as a bare infrastructure error. Its row has the cause.
    if outcome.get("status") == "infrastructure_error" and isinstance(recorded, dict) and recorded.get("error"):
        outcome["error"] = recorded["error"]


def _recorded_stop_reason(event: dict[str, Any]) -> str | None:
    """Return why folder resolution stopped. The comment must appear even when this is not readable."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return None
    from src.platform.aws.run_registry import get_run

    try:
        run = get_run(_resolve_run_id(event))
    except (BotoCoreError, ClientError) as error:
        logger.warning("run failure not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
        return None
    failure = run.get("failure") if run else None
    reason = failure.get("summary") if isinstance(failure, dict) else None
    return reason if isinstance(reason, str) and reason else None


def _load_folder_rows(event: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Return the recorded folder rows of a stopped run. None means that they are not readable."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return None
    from src.platform.aws.run_registry import list_folder_records

    try:
        return list_folder_records(_resolve_run_id(event))
    except (BotoCoreError, ClientError) as error:
        logger.warning("folder results not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
        return None


def _pipeline_progress(event: dict[str, Any], action: str) -> int | None:
    """Return the step that succeeded last on this commit, or 0. None means that it is not known.

    The gate of the next apply or destroy reads the same records.
    """
    webhook = event["webhook_info"]
    steps = event.get("steps")
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME") or not steps or not webhook.get("trigger_id"):
        return None
    from src.platform.aws import run_registry

    # A destroy preview lists the steps in reverse. The recorded hash covers the written order.
    written = reversed(steps) if action == "plan_destroy" else steps
    pipeline = Pipeline(webhook["pipeline"], tuple(Step(tuple(folders)) for folders in written))
    completed: list[tuple[int, int]] = []
    try:
        for step in range(1, checkpoint_count(pipeline) + 1):
            record = run_registry.find_latest_successful_pipeline_checkpoint(
                trigger_id=webhook["trigger_id"],
                repo_name=webhook["repo_name"],
                pipeline=pipeline.name,
                action="destroy" if action == "plan_destroy" else "apply",
                step_index=step,
                pr_number=webhook["pr_number"],
                commit_hash=webhook["commit_hash"],
                pipeline_sha256=canonical_pipeline_sha256(pipeline),
            )
            # No step can follow one that never succeeded.
            if record is None:
                break
            completed.append((int(record["pipeline_checkpoint_completed_at"]), step))
    except (BotoCoreError, ClientError, run_registry.RunRegistryError) as error:
        logger.warning("pipeline progress not read: %s", type(error).__name__, extra={"run_id": _resolve_run_id(event)})
        return None
    return max(completed)[1] if completed else 0


def _terminal_status(
    outcomes: list[dict[str, Any]], skipped: list[dict[str, Any]]
) -> str:
    if not outcomes and skipped:
        return "skipped"
    terminal = "succeeded"
    for item in outcomes + skipped:
        status = str(item.get("status") or "")
        if (
            status in {"failed", "infrastructure_error"}
            or item.get("succeeded") is False
        ):
            return "failed"
        if status == "in_progress":
            terminal = "skipped"
    return terminal


def _run_drift_detected(
    outcomes: list[dict[str, Any]],
    action: str,
) -> bool | None:
    if action != "drift":
        return None
    has_unknown = False
    for outcome in outcomes:
        value = outcome.get("drift_detected")
        if value is True:
            return True
        if value is not False:
            has_unknown = True
    if outcomes and not has_unknown:
        return False
    return None


def _successful_pipeline_checkpoint_metadata(event: dict[str, Any]) -> dict[str, Any] | None:
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return None
    pipeline = webhook.get("pipeline")
    if pipeline is None:
        return None
    step_index = webhook.get("pipeline_step_index")
    step_count = webhook.get("pipeline_step_count")
    pipeline_sha256 = webhook.get("pipeline_sha256")
    trigger_id = webhook.get("trigger_id")
    repo_name = webhook.get("repo_name")
    pr_number = webhook.get("pr_number")
    commit_hash = webhook.get("commit_hash")
    action = str(event.get("action") or webhook.get("action") or "")
    if action not in {"apply", "destroy"}:
        return None
    if not isinstance(pipeline, str) or not pipeline:
        raise ValueError("pipeline must be a non-empty string")
    if type(step_index) is not int or step_index < 1:
        raise ValueError("pipeline_step_index must be an integer >= 1")
    if type(step_count) is not int or step_count < 1 or step_index > step_count:
        raise ValueError("pipeline_step_count must be an integer >= pipeline_step_index")
    if not isinstance(pipeline_sha256, str) or not pipeline_sha256:
        raise ValueError("pipeline_sha256 must be a non-empty string")
    if not isinstance(trigger_id, str) or not trigger_id:
        raise ValueError("trigger_id is required for pipeline checkpoint registry metadata")
    if not isinstance(repo_name, str) or not repo_name:
        raise ValueError("repo_name is required for pipeline checkpoint registry metadata")
    if type(pr_number) is not int or pr_number < 1:
        raise ValueError("pr_number is required for pipeline checkpoint registry metadata")
    if not isinstance(commit_hash, str) or len(commit_hash) != 40:
        raise ValueError("commit_hash is required for pipeline checkpoint registry metadata")
    return {
        "trigger_id": trigger_id,
        "repo_name": repo_name,
        "pipeline": pipeline,
        "action": action,
        "step_index": step_index,
        "step_count": step_count,
        "pipeline_sha256": pipeline_sha256,
        "pr_number": pr_number,
        "commit_hash": commit_hash.lower(),
    }


def _save_unmerged_applies(
    run_id: str, outcomes: list[dict[str, Any]], unmerged: dict[str, UnmergedApply]
) -> None:
    """Keep the posted warning for the console, which cannot ask GitHub itself."""
    from src.platform.aws.run_registry import set_folder_unmerged_apply

    for outcome in outcomes:
        earlier = unmerged.get(outcome["folder"])
        if earlier is None:
            continue
        try:
            set_folder_unmerged_apply(
                run_id=run_id,
                folder=outcome["folder"],
                execution_id=str(outcome.get("execution_id") or outcome.get("exec_id")),
                unmerged_apply=earlier.registry_field(int(time.time())),
            )
        except (BotoCoreError, ClientError) as error:
            logger.warning(
                "unmerged apply warning not saved: %s", type(error).__name__, extra={"run_id": run_id}
            )


def _persist_folder_records(
    event: dict[str, Any],
    outcomes: list[dict[str, Any]],
    action: str,
    *,
    skipped: list[dict[str, Any]] | None = None,
    unmerged: dict[str, UnmergedApply] | None = None,
) -> str:
    """Write folder rows and console warnings. Leave the run row non-terminal."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return _terminal_status(outcomes, skipped or list(event.get("skipped", [])))
    from src.platform.aws.run_registry import put_folder_record

    run_id = _resolve_run_id(event)
    skipped_items = skipped if skipped is not None else list(event.get("skipped", []))
    terminal = _terminal_status(outcomes, skipped_items)
    for outcome in outcomes + skipped_items:
        status = str(
            outcome.get("status")
            or ("succeeded" if outcome.get("succeeded") else "failed")
        )
        folder = str(outcome.get("folder") or "")
        config_failure = is_config_failure(outcome)
        if not folder or config_failure:
            if config_failure:
                put_folder_record(
                    run_id=run_id,
                    folder="config",
                    account_id=str(outcome.get("account_id") or ""),
                    execution_id=str(
                        outcome.get("execution_id")
                        or outcome.get("exec_id")
                        or f"config-{run_id}"
                    ),
                    attempt=int(outcome.get("attempt") or 0),
                    status=status,
                    manifest_s3_uri=outcome.get("manifest_s3_uri")
                    if isinstance(outcome.get("manifest_s3_uri"), str)
                    else None,
                    outcome=outcome,
                    deadline_at=str(event["deadline_at"])
                    if isinstance(event.get("deadline_at"), str)
                    else None,
                    step_index=registry_step_index_from_state(outcome.get("step_index")),
                )
            continue
        execution_id = outcome.get("execution_id") or outcome.get("exec_id")
        if not isinstance(execution_id, str):
            execution_id = f"skipped-{folder}"
        raw_pointers = outcome.get("pointers")
        pointers: dict[str, Any] = (
            raw_pointers if isinstance(raw_pointers, dict) else {}
        )
        manifest_uri = outcome.get("manifest_s3_uri")
        if not isinstance(manifest_uri, str):
            pointer_manifest = pointers.get("manifest")
            manifest_uri = (
                pointer_manifest if isinstance(pointer_manifest, str) else None
            )
        manifest_digest = outcome.get("manifest_sha256")
        if not isinstance(manifest_digest, str):
            manifest_digest = None
        put_folder_record(
            run_id=run_id,
            folder=folder,
            account_id=str(outcome.get("account_id") or ""),
            execution_id=execution_id,
            attempt=int(outcome.get("attempt") or 0),
            status=status,
            manifest_s3_uri=manifest_uri if isinstance(manifest_uri, str) else None,
            manifest_sha256=manifest_digest,
            checks=outcome.get("checks"),
            outcome=outcome,
            deadline_at=str(event["deadline_at"])
            if isinstance(event.get("deadline_at"), str)
            else None,
            drift_detected=outcome.get("drift_detected")
            if type(outcome.get("drift_detected")) is bool
            else None,
            step_index=registry_step_index_from_state(outcome.get("step_index")),
        )
    _save_unmerged_applies(run_id, outcomes, unmerged or {})
    return terminal


def _terminalize_run_registry(
    event: dict[str, Any],
    outcomes: list[dict[str, Any]],
    action: str,
    terminal: str,
    *,
    skipped: list[dict[str, Any]] | None = None,
) -> None:
    """Set the run row to a terminal status without granting pipeline checkpoint credit."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return
    from src.platform.aws.run_registry import update_run_status

    run_id = _resolve_run_id(event)
    skipped_items = skipped if skipped is not None else list(event.get("skipped", []))
    update_run_status(
        run_id,
        terminal,
        drift_detected=_run_drift_detected(outcomes + skipped_items, action),
    )


def _grant_pipeline_checkpoint_registry(
    event: dict[str, Any],
    action: str,
    terminal: str,
) -> bool:
    """Index a successful pipeline mutation step after GitHub publication is durable."""
    if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
        return False
    if action not in {"apply", "destroy"} or terminal != "succeeded":
        return False
    from src.platform.aws.run_registry import mark_pipeline_checkpoint_succeeded

    metadata = _successful_pipeline_checkpoint_metadata(event)
    if metadata is None:
        return False
    return mark_pipeline_checkpoint_succeeded(_resolve_run_id(event), **metadata)


def grant_pipeline_checkpoint_from_publication_bundle(bundle: dict[str, Any], *, run_id: str) -> bool:
    """Grant checkpoint credit described by a deferred delivery bundle."""
    snapshot = bundle.get("event_snapshot")
    if not isinstance(snapshot, dict):
        return False
    deliver_event = {**snapshot, "run_id": run_id}
    outcomes = bundle.get("outcomes")
    if not isinstance(outcomes, list):
        outcomes = []
    skipped_items = list(bundle.get("skipped") or [])
    action = str(bundle.get("action") or deliver_event.get("action") or "plan")
    terminal = str(bundle.get("terminal") or _terminal_status(outcomes, skipped_items))
    return _grant_pipeline_checkpoint_registry(deliver_event, action, terminal)


def _finalize_run_registry(
    event: dict[str, Any],
    outcomes: list[dict[str, Any]],
    action: str,
    terminal: str,
    *,
    skipped: list[dict[str, Any]] | None = None,
) -> None:
    """Terminalize the run row and grant pipeline checkpoint credit when publication already happened."""
    _terminalize_run_registry(event, outcomes, action, terminal, skipped=skipped)
    _grant_pipeline_checkpoint_registry(event, action, terminal)


def _persist_terminal_job_result(
    event: dict[str, Any],
    outcomes: list[dict[str, Any]],
    action: str,
    *,
    skipped: list[dict[str, Any]] | None = None,
    unmerged: dict[str, UnmergedApply] | None = None,
    terminal_override: str | None = None,
) -> str:
    """Persist folder evidence and terminal run status before deferred GitHub delivery."""
    computed = _persist_folder_records(
        event, outcomes, action, skipped=skipped, unmerged=unmerged
    )
    terminal = terminal_override if terminal_override is not None else computed
    _terminalize_run_registry(event, outcomes, action, terminal, skipped=skipped)
    return terminal


def _update_run_registry(
    event: dict[str, Any],
    outcomes: list[dict[str, Any]],
    action: str,
    *,
    skipped: list[dict[str, Any]] | None = None,
    unmerged: dict[str, UnmergedApply] | None = None,
) -> None:
    terminal = _persist_folder_records(
        event, outcomes, action, skipped=skipped, unmerged=unmerged
    )
    _finalize_run_registry(event, outcomes, action, terminal, skipped=skipped)
