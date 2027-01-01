# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Domain adapters for intent token persistence."""
from __future__ import annotations

from src.domain.intent.models import FolderPlanPin, IntentRecord
from src.platform.aws.intent_registry import (
    IntentRegistryError,
    delete_unused_intent_record,
    get_intent_record,
    mark_intent_record_used,
    put_intent_record,
    update_intent_comment_metadata,
)


def intent_from_dict(item: dict) -> IntentRecord:
    pins_raw = item.get("folder_pins") or []
    pins: list[FolderPlanPin] = []
    for pin in pins_raw:
        if not isinstance(pin, dict):
            raise IntentRegistryError("invalid folder_pins entry")
        pins.append(
            FolderPlanPin(
                folder=str(pin["folder"]),
                source_run_id=str(pin["source_run_id"]),
                plan_sha256=str(pin["plan_sha256"]),
                plan_artifact_name=str(pin["plan_artifact_name"]),
                account_id=str(pin["account_id"]),
                tf_runtime=str(pin["tf_runtime"]),
                account_binding=dict(pin["account_binding"]),
            )
        )
    return IntentRecord(
        token=str(item["token"]),
        trigger_id=str(item["trigger_id"]),
        pr_number=int(item["pr_number"]),
        action=str(item["action"]),
        source_run_id=str(item["source_run_id"]),
        folders=tuple(str(folder) for folder in item.get("folders") or []),
        commit_hash=str(item["commit_hash"]),
        folder_pins=tuple(pins),
        expires_at=int(item["expires_at"]),
        used=bool(item.get("used")),
        pipeline=str(item["pipeline"]) if item.get("pipeline") is not None else None,
        step_index=int(item["step_index"]) if item.get("step_index") is not None else None,
        step_count=int(item["step_count"]) if item.get("step_count") is not None else None,
        pipeline_sha256=str(item["pipeline_sha256"]) if item.get("pipeline_sha256") is not None else None,
        requested_comment_id=(
            int(item["requested_comment_id"])
            if item.get("requested_comment_id") is not None
            else None
        ),
        requested_comment_body=(
            str(item["requested_comment_body"])
            if item.get("requested_comment_body") is not None
            else None
        ),
        intent_comment_id=(
            int(item["intent_comment_id"])
            if item.get("intent_comment_id") is not None
            else None
        ),
        intent_id=str(item["intent_id"]) if item.get("intent_id") is not None else None,
        requested_by=str(item["requested_by"]) if item.get("requested_by") is not None else None,
    )


def put_intent(record: IntentRecord) -> None:
    put_intent_record(record.to_dict())


def get_intent(token: str) -> IntentRecord | None:
    item = get_intent_record(token)
    if not item:
        return None
    return intent_from_dict(item)


def mark_intent_used(token: str, *, trigger_id: str, pr_number: int, now: int | None = None) -> IntentRecord:
    return intent_from_dict(mark_intent_record_used(token, trigger_id=trigger_id, pr_number=pr_number, now=now))


def store_intent_comment_metadata(
    token: str,
    *,
    requested_comment_id: int | None = None,
    requested_comment_body: str | None = None,
    intent_comment_id: int | None = None,
) -> None:
    update_intent_comment_metadata(
        token,
        requested_comment_id=requested_comment_id,
        requested_comment_body=requested_comment_body,
        intent_comment_id=intent_comment_id,
    )


def delete_unused_intent(token: str) -> bool:
    return delete_unused_intent_record(token)
