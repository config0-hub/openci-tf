# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Lookup fresh successful plan runs for apply/destroy intent gates."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from typing import Any

from src.domain.engine.manifest import (
    validate_manifest_binding,
    validate_manifest_schema,
)
from src.domain.engine.artifact_limits import (
    MAX_BINARY_PLAN_BYTES,
    MAX_MANIFEST_BYTES,
    MAX_PLAN_METADATA_BYTES,
    MAX_RAW_ARTIFACT_BYTES,
)
from src.domain.engine.artifact_paths import pointer_type_for_action
from src.domain.engine.artifact_paths import (
    manifest_key,
    parse_execution_pointer,
    pr_executions_prefix,
    pr_pointer_key,
)
from src.domain.engine.checks import MAX_CHECKS_JSON_BYTES, blocks_mutation, parse_plan_checks
from src.domain.engine.outer_execution_id import parse_outer_run_epoch
from src.domain.engine.plan_artifacts import validate_plan_artifact_metadata
from src.domain.intent.models import FolderPlanPin
from src.platform.aws.s3 import get_bounded_json, get_object_bytes, list_execution_prefixes
from src.platform.aws.run_registry import get_folder_record, get_run, list_runs_for_repo


@dataclass(frozen=True)
class PlanLookupResult:
    """Outcome of resolving the newest fresh plan run for intent creation."""

    match: dict[str, Any] | None
    stale: bool = False


@dataclass(frozen=True)
class CheckedPlans:
    """One trusted tree and one strongly consistent prefix listing per request."""

    trigger_id: str
    rules_tree: str
    execution_ids: tuple[str, ...]


def load_checked_plans(
    *, trigger_id: str, repo_name: str, pr_number: int, rules_tree: str | None, max_scan: int = 100,
) -> CheckedPlans | None:
    if rules_tree is None:
        return None
    ids = list_execution_prefixes(
        os.environ["TMP_BUCKET_NAME"], pr_executions_prefix(repo_name, pr_number), max_scan=max_scan,
    )
    return CheckedPlans(trigger_id, rules_tree, ids)


def _pr_number(notification_target: object) -> int | None:
    if not isinstance(notification_target, dict):
        return None
    if notification_target.get("type") != "github_pr":
        return None
    pr_number = notification_target.get("pr_number")
    return pr_number if isinstance(pr_number, int) and pr_number > 0 else None


def _plan_action_for_mutation(action: str) -> str:
    if action == "apply":
        return "plan"
    if action == "destroy":
        return "plan_destroy"
    raise ValueError(f"unsupported mutation action: {action}")


def _plan_artifact_name(action: str) -> str:
    if action == "apply":
        return "plan.tfplan"
    if action == "destroy":
        return "destroy.plan.tfplan"
    raise ValueError(f"unsupported mutation action: {action}")


def _plan_metadata_artifact_name(required_plan_action: str) -> str:
    if required_plan_action == "plan_destroy":
        return "destroy-plan-metadata.json"
    return "plan-metadata.json"


def _metadata_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return True
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return parsed <= datetime.now(timezone.utc)


def _manifest_entry(
    manifest: dict[str, Any], artifact_name: str
) -> dict[str, Any] | None:
    entries = manifest.get("entries") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("name") != artifact_name:
            continue
        expires_at = entry.get("expires_at")
        if _metadata_expired(expires_at if isinstance(expires_at, str) else None):
            return None
        checksum = entry.get("checksum")
        size = entry.get("size")
        if not isinstance(checksum, str) or len(checksum) != 64:
            return None
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return None
        return entry
    return None


def _manifest_entry_checksum(
    manifest: dict[str, Any], artifact_name: str
) -> str | None:
    entry = _manifest_entry(manifest, artifact_name)
    if entry is None:
        return None
    checksum = entry.get("checksum")
    return checksum if isinstance(checksum, str) else None


def _newer_plan_committed(manifest: dict, checked_plans: CheckedPlans) -> bool:
    """A failure never advances the success pointer. Inspect exact keys, not that pointer."""
    run_id = manifest["run_id"]
    epoch = parse_outer_run_epoch(run_id)
    if epoch is None or run_id not in checked_plans.execution_ids:
        return True
    bucket, repo = manifest["tmp_bucket"], manifest["repo_name"]
    pr, pointer = manifest["pr_number"], manifest["pointer_type"]
    for other in checked_plans.execution_ids:
        other_epoch = parse_outer_run_epoch(other)
        if other_epoch is None:
            return True
        if other == run_id or other_epoch < epoch:
            continue
        key = manifest_key(repo, other, manifest["folder"], pr_number=pr, pointer_type=pointer)
        newer = get_bounded_json(bucket, key, MAX_MANIFEST_BYTES)
        if newer is None:
            continue
        validate_manifest_schema(newer, pr_number=pr, pointer_type=pointer)
        same_scope = ("repo_name", "pr_number", "pointer_type", "folder", "tmp_bucket")
        if newer["run_id"] != other or any(newer.get(k) != manifest[k] for k in same_scope):
            return True
        # Drift shares the plan prefix. Destroy shares the destroy-plan prefix.
        if newer["action"] != manifest["action"] or newer["commit_hash"] != manifest["commit_hash"]:
            continue
        owner = get_run(other)
        if not owner or owner.get("trigger_id") in (None, checked_plans.trigger_id):
            return True
    return False


def validate_checked_plan(
    *, checked_plans: CheckedPlans | None, manifest: dict, metadata: dict, record: dict, run: dict,
    pr_number: int | None, bucket: str,
) -> bool:
    """Both lookup routes must prove the current decision belongs to this exact plan."""
    if checked_plans is None:
        return "rules_tree" not in manifest and "checks" not in record
    if manifest.get("rules_tree") != checked_plans.rules_tree or manifest.get("failure_reason"):
        return False
    if pr_number is None or manifest.get("pr_number") != pr_number or manifest["tmp_bucket"] != bucket:
        return False
    if manifest.get("pointer_type") != pointer_type_for_action(manifest["action"]):
        return False
    if run.get("status") != "succeeded" or run.get("trigger_id") != checked_plans.trigger_id:
        return False
    if _pr_number(run.get("notification_target")) != pr_number:
        return False
    if any(run.get(k) != manifest[k] for k in ("repo_name", "run_id", "commit_hash")):
        return False
    folder_fields = ("execution_id", "attempt", "account_id", "folder", "manifest_s3_uri", "manifest_sha256")
    if record.get("status") != "succeeded" or any(record.get(k) != manifest[k] for k in folder_fields):
        return False
    entry = _manifest_entry(manifest, "checks.json")
    if not entry or entry["expires_at"] != metadata["expires_at"]:
        return False
    key = entry["s3_uri"].removeprefix(f"s3://{bucket}/")
    body = get_object_bytes(bucket, key, MAX_CHECKS_JSON_BYTES)
    if not body or len(body) != entry["size"] or hashlib.sha256(body).hexdigest() != entry["checksum"]:
        return False
    checks = parse_plan_checks(body, metadata=metadata, rules_commit=manifest["rules_commit"],
                               rules_tree=checked_plans.rules_tree)
    if blocks_mutation(checks) or checks != record.get("checks"):
        return False
    return not _newer_plan_committed(manifest, checked_plans)


def _bound_plan_manifest(
    *, tmp_bucket: str, resolved_repo: str, run_id: str, folder: str, pr_number: int | None,
    required_plan_action: str, commit_hash: str, account_id: str, manifest_sha256: str,
) -> dict[str, Any] | None:
    key = manifest_key(
        resolved_repo, run_id, folder, pr_number=pr_number,
        pointer_type=pointer_type_for_action(required_plan_action) if pr_number is not None else None,
    )
    try:
        manifest = get_bounded_json(tmp_bucket, key, MAX_MANIFEST_BYTES)
    except (TypeError, ValueError, RecursionError):
        return None
    if not manifest:
        return None
    try:
        validate_manifest_schema(
            manifest,
            pr_number=pr_number,
            pointer_type=pointer_type_for_action(required_plan_action)
            if pr_number is not None
            else None,
        )
        validate_manifest_binding(
            manifest,
            run_id=run_id,
            repo_name=resolved_repo,
            commit_hash=commit_hash,
            account_id=account_id,
            folder=folder,
            action=required_plan_action,
            attempt=int(manifest.get("attempt") or 0),
        )
    except (TypeError, ValueError):
        return None
    if manifest.get("manifest_sha256") != manifest_sha256:
        return None
    return manifest


def pinned_plan_output(
    *, pin: FolderPlanPin, repo_name: str, pr_number: int, action: str, commit_hash: str,
) -> str:
    """Read only bounded, checksum-matched display text from the exact pinned execution."""
    bucket = os.environ["TMP_BUCKET_NAME"]
    row = get_folder_record(pin.source_run_id, pin.folder)
    if not row or row.get("status") != "succeeded":
        return ""
    manifest = _bound_plan_manifest(
        tmp_bucket=bucket, resolved_repo=repo_name, run_id=pin.source_run_id, folder=pin.folder,
        pr_number=pr_number, required_plan_action=_plan_action_for_mutation(action),
        commit_hash=commit_hash, account_id=pin.account_id, manifest_sha256=row.get("manifest_sha256", ""),
    )
    if not manifest or _manifest_entry_checksum(manifest, pin.plan_artifact_name) != pin.plan_sha256:
        return ""
    entry = _manifest_entry(manifest, "destroy.plan.out" if action == "destroy" else "tf/plan.out")
    if not entry or manifest["tmp_bucket"] != bucket:
        return ""
    key = entry["s3_uri"].removeprefix(f"s3://{bucket}/")
    try:
        body = get_object_bytes(bucket, key, MAX_RAW_ARTIFACT_BYTES)
        if body and len(body) == entry["size"] and hashlib.sha256(body).hexdigest() == entry["checksum"]:
            return body.decode("utf-8")
    except ValueError:
        return ""
    return ""


def _folder_plan_sha256(
    run_id: str,
    folder: str,
    artifact_name: str,
    *,
    required_plan_action: str,
    commit_hash: str,
    account_id: str,
    expected_tf_runtime: str,
    repo_name: str,
    pr_number: int | None = None,
    checked_plans: CheckedPlans | None = None,
    read_run: Callable[[str], dict[str, Any] | None] | None = None,
) -> str | None:
    record = get_folder_record(run_id, folder)
    if not record or record.get("status") != "succeeded":
        return None
    manifest_sha256 = record.get("manifest_sha256")
    if not isinstance(manifest_sha256, str):
        return None
    tmp_bucket = os.environ.get("TMP_BUCKET_NAME", "")
    if not tmp_bucket:
        return None
    run = (read_run or get_run)(run_id)
    if not run:
        return None
    resolved_repo = repo_name or str(run.get("repo_name") or "")
    manifest = _bound_plan_manifest(
        tmp_bucket=tmp_bucket, resolved_repo=resolved_repo, run_id=run_id, folder=folder,
        pr_number=pr_number, required_plan_action=required_plan_action, commit_hash=commit_hash,
        account_id=account_id, manifest_sha256=manifest_sha256,
    )
    if manifest is None:
        return None
    checksum = _manifest_entry_checksum(manifest, artifact_name)
    if not checksum:
        return None
    metadata_name = _plan_metadata_artifact_name(required_plan_action)
    metadata_entry = _manifest_entry(manifest, metadata_name)
    if metadata_entry is None:
        return None
    metadata_uri = metadata_entry.get("s3_uri")
    if not isinstance(metadata_uri, str) or not metadata_uri.startswith("s3://"):
        return None
    metadata_bucket, metadata_key = metadata_uri[5:].split("/", 1)
    try:
        metadata_body = get_object_bytes(
            metadata_bucket, metadata_key, MAX_PLAN_METADATA_BYTES
        )
    except ValueError:
        return None
    if metadata_body is None:
        return None
    if len(metadata_body) != int(metadata_entry.get("size") or -1):
        return None
    metadata_checksum = hashlib.sha256(metadata_body).hexdigest()
    committed_metadata_checksum = metadata_entry.get("checksum")
    if metadata_checksum != committed_metadata_checksum:
        return None
    try:
        plan_metadata = json.loads(metadata_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(plan_metadata, dict):
        return None
    try:
        validate_plan_artifact_metadata(
            metadata=plan_metadata,
            bucket=tmp_bucket,
            repo_name=resolved_repo,
            run_id=run_id,
            commit_hash=commit_hash,
            account_id=account_id,
            folder=folder,
            action=required_plan_action,
            expected_tf_runtime=expected_tf_runtime,
            pr_number=pr_number,
            pointer_type=pointer_type_for_action(required_plan_action)
            if pr_number is not None
            else None,
        )
    except ValueError:
        return None
    if plan_metadata["sha256"] != checksum or _metadata_expired(plan_metadata["expires_at"]):
        return None
    try:
        admitted = validate_checked_plan(
            checked_plans=checked_plans, manifest=manifest, metadata=plan_metadata, record=record,
            run=run, pr_number=pr_number, bucket=tmp_bucket,
        )
    except (ValueError, TypeError, RecursionError):
        return None
    if not admitted:
        return None
    for entry in manifest.get("entries") or []:
        if not isinstance(entry, dict) or entry.get("name") != artifact_name:
            continue
        uri = entry.get("s3_uri")
        if not isinstance(uri, str) or not uri.startswith("s3://"):
            return None
        bucket, key = uri[5:].split("/", 1)
        try:
            body = get_object_bytes(bucket, key, MAX_BINARY_PLAN_BYTES)
        except ValueError:
            return None
        if body is None or len(body) != entry["size"]:
            return None
        if hashlib.sha256(body).hexdigest() != checksum:
            return None
        return checksum
    return None


def _plan_run_from_pointer(
    *,
    repo_name: str,
    pr_number: int,
    folder: str,
    mutation_action: str,
    commit_hash: str,
    account_id: str,
    expected_tf_runtime: str,
    checked_plans: CheckedPlans | None,
    read_run: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any] | None:
    tmp_bucket = os.environ.get("TMP_BUCKET_NAME", "")
    if not tmp_bucket:
        return None
    required_plan_action = _plan_action_for_mutation(mutation_action)
    pointer_key = pr_pointer_key(
        repo_name=repo_name,
        pr_number=pr_number,
        folder_path=folder,
        pointer_type=pointer_type_for_action(required_plan_action),
    )
    pointer_body = get_object_bytes(tmp_bucket, pointer_key, max_bytes=128)
    if pointer_body is None:
        return None
    try:
        execution_id = parse_execution_pointer(pointer_body.decode("utf-8"))
    except ValueError:
        return None
    artifact_name = _plan_artifact_name(mutation_action)
    sha256 = _folder_plan_sha256(
        execution_id,
        folder,
        artifact_name,
        required_plan_action=required_plan_action,
        commit_hash=commit_hash,
        account_id=account_id,
        expected_tf_runtime=expected_tf_runtime,
        repo_name=repo_name,
        pr_number=pr_number,
        checked_plans=checked_plans,
        read_run=read_run,
    )
    if not sha256:
        return None
    return {
        "run_id": execution_id,
        "folder": folder,
        "plan_sha256": sha256,
        "plan_artifact_name": artifact_name,
        "tf_runtime": expected_tf_runtime,
    }


def _plan_superseded(
    *,
    trigger_id: str,
    pr_number: int,
    folder: str,
    plan_run_id: str,
    commit_hash: str,
    required_plan_action: str,
    checked: bool,
    max_scan: int = 100,
) -> bool:
    """Also refuse incomplete newer decisions visible in the registry before manifest commit."""
    plan_epoch = parse_outer_run_epoch(plan_run_id)
    if plan_epoch is None:
        return False
    cursor: str | None = None
    scanned = 0
    while scanned < max_scan:
        limit = min(25, max_scan - scanned)
        runs, cursor = list_runs_for_repo(trigger_id, limit=limit, cursor=cursor)
        scanned += max(len(runs), 1)
        for run in runs:
            action = str(run.get("action") or "")
            # A later folder can fail after this folder has already changed.
            # Only the selected folder's mutation result establishes success.
            if action not in {required_plan_action, "apply", "destroy"}:
                continue
            if _pr_number(run.get("notification_target")) != pr_number:
                continue
            if str(run.get("commit_hash") or "").lower() != commit_hash.lower():
                continue
            run_id = str(run.get("run_id") or "")
            if not run_id:
                continue
            epoch = parse_outer_run_epoch(run_id)
            if epoch is None or epoch <= plan_epoch:
                continue
            folder_record = get_folder_record(run_id, folder)
            if action == required_plan_action:
                if folder_record and (checked or "checks" in folder_record):
                    return True
                if checked and not folder_record and run.get("status") not in {"succeeded", "failed", "skipped"}:
                    return True
            elif folder_record and folder_record.get("status") == "succeeded":
                return True
        if not cursor:
            break
        # Runs come newest first, so no later page holds a run newer than the plan. The
        # epoch in a run id is taken up to one second after its created_at.
        last_created_at = runs[-1].get("created_at") if runs else None
        if not checked and type(last_created_at) is int and last_created_at + 1 < plan_epoch // 1000:
            return False
    if checked and cursor:
        oldest = parse_outer_run_epoch(runs[-1].get("run_id")) if runs else None
        return oldest is None or oldest >= plan_epoch
    return False


def _with_plan_created_at(
    match: dict[str, Any],
    *,
    read_run: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    run_id = str(match.get("run_id") or "")
    run = (read_run or get_run)(run_id) if run_id else None
    created_at = run.get("created_at") if isinstance(run, dict) else None
    if type(created_at) is not int or created_at <= 0:
        return match
    return {**match, "created_at": created_at}


def find_pinned_plan_run(
    *,
    source_run_id: str,
    trigger_id: str,
    repo_name: str,
    pr_number: int,
    folder: str,
    mutation_action: str,
    commit_hash: str,
    account_id: str,
    expected_tf_runtime: str,
    checked_plans: CheckedPlans | None,
) -> PlanLookupResult:
    """Recheck the exact source. A newer unchecked preview alone does not revoke it."""
    required_action = _plan_action_for_mutation(mutation_action)
    artifact = _plan_artifact_name(mutation_action)
    run = get_run(source_run_id)
    if (
        not run or run.get("run_id") != source_run_id
        or run.get("trigger_id") != trigger_id or run.get("repo_name") != repo_name
        or run.get("action") != required_action or run.get("commit_hash") != commit_hash
        or _pr_number(run.get("notification_target")) != pr_number
    ):
        return PlanLookupResult(None)
    checksum = _folder_plan_sha256(
        source_run_id, folder, artifact, required_plan_action=required_action,
        commit_hash=commit_hash, account_id=account_id, expected_tf_runtime=expected_tf_runtime,
        repo_name=repo_name, pr_number=pr_number, checked_plans=checked_plans,
        read_run=lambda _: run,
    )
    if not checksum or _plan_superseded(
        trigger_id=trigger_id, pr_number=pr_number, folder=folder, plan_run_id=source_run_id,
        commit_hash=commit_hash, required_plan_action=required_action, checked=checked_plans is not None,
    ):
        return PlanLookupResult(None, stale=True)
    return PlanLookupResult({
        "run_id": source_run_id,
        "folder": folder,
        "plan_sha256": checksum,
        "plan_artifact_name": artifact,
        "tf_runtime": expected_tf_runtime,
        "created_at": run.get("created_at"),
    })


def find_newest_fresh_plan_run(
    *,
    trigger_id: str,
    repo_name: str,
    pr_number: int,
    folder: str,
    mutation_action: str,
    commit_hash: str,
    account_id: str,
    expected_tf_runtime: str,
    max_scan: int = 100,
    checked_plans: CheckedPlans | None = None,
) -> PlanLookupResult:
    """Return the newest successful plan run for a PR folder, or None."""
    required_plan_action = _plan_action_for_mutation(mutation_action)
    artifact_name = _plan_artifact_name(mutation_action)
    read_run = cache(get_run)
    pointer_match = _plan_run_from_pointer(
        repo_name=repo_name,
        pr_number=pr_number,
        folder=folder,
        mutation_action=mutation_action,
        commit_hash=commit_hash,
        account_id=account_id,
        expected_tf_runtime=expected_tf_runtime,
        checked_plans=checked_plans,
        read_run=read_run,
    )
    if pointer_match is not None:
        if _plan_superseded(
            required_plan_action=required_plan_action,
            checked=checked_plans is not None,
            trigger_id=trigger_id,
            pr_number=pr_number,
            folder=folder,
            plan_run_id=str(pointer_match["run_id"]),
            commit_hash=commit_hash,
            max_scan=max_scan,
        ):
            return PlanLookupResult(match=None, stale=True)
        pointer_match = _with_plan_created_at(pointer_match, read_run=read_run)
        return PlanLookupResult(match=pointer_match)
    cursor: str | None = None
    scanned = 0
    while scanned < max_scan:
        limit = min(25, max_scan - scanned)
        runs, cursor = list_runs_for_repo(trigger_id, limit=limit, cursor=cursor)
        scanned += max(len(runs), 1)
        for run in runs:
            if run.get("status") != "succeeded":
                continue
            if str(run.get("action") or "") != required_plan_action:
                continue
            if str(run.get("commit_hash") or "").lower() != commit_hash.lower():
                continue
            if _pr_number(run.get("notification_target")) != pr_number:
                continue
            run_id = str(run.get("run_id") or "")
            if not run_id:
                continue
            folder_record = get_folder_record(run_id, folder)
            if not folder_record or folder_record.get("status") != "succeeded":
                continue
            # The run may have finished since the pointer route read it, so read it again.
            read_run = cache(get_run)
            sha256 = _folder_plan_sha256(
                run_id,
                folder,
                artifact_name,
                required_plan_action=required_plan_action,
                commit_hash=commit_hash,
                account_id=account_id,
                expected_tf_runtime=expected_tf_runtime,
                repo_name=repo_name,
                pr_number=pr_number,
                checked_plans=checked_plans,
                read_run=read_run,
            )
            if not sha256:
                continue
            match = {
                "run_id": run_id,
                "folder": folder,
                "plan_sha256": sha256,
                "plan_artifact_name": artifact_name,
                "tf_runtime": expected_tf_runtime,
            }
            match = _with_plan_created_at(match, read_run=read_run)
            if _plan_superseded(
                required_plan_action=required_plan_action,
                checked=checked_plans is not None,
                trigger_id=trigger_id,
                pr_number=pr_number,
                folder=folder,
                plan_run_id=run_id,
                commit_hash=commit_hash,
                max_scan=max_scan,
            ):
                return PlanLookupResult(match=None, stale=True)
            return PlanLookupResult(match=match)
        if not cursor:
            break
    return PlanLookupResult(match=None)
