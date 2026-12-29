# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Presign and URI-confinement security helpers for artifact access."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from src.domain.engine.artifact_paths import FolderArtifactKeys
from src.domain.engine.run_artifact_layout import RunArtifactLayout, build_run_artifact_layout
from src.domain.run.pr_context import pr_number_from_run_record


def _artifact_layout(run: dict[str, Any], run_id: str, folder: str) -> RunArtifactLayout:
    return build_run_artifact_layout(
        repo_name=str(run.get("repo_name") or ""),
        run_id=run_id,
        folder_path=folder,
        action=str(run.get("action") or ""),
        pr_number=pr_number_from_run_record(run),
    )


def _artifact_expired(expires_at: str | None) -> bool:
    if not expires_at:
        return True
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return parsed <= datetime.now(timezone.utc)


def _presign_ttl(expires_at: str | None, *, default: int = 900) -> int:
    if not expires_at:
        return 0
    try:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return 0
    remaining = int((parsed - datetime.now(timezone.utc)).total_seconds())
    if remaining <= 0:
        return 0
    return min(default, remaining)


def _authorized_entry_uri(
    *,
    name: str,
    uri: str,
    tmp_bucket: str,
    done_bucket: str,
    execution_id: str,
    keys: FolderArtifactKeys,
) -> bool:
    if not uri.startswith("s3://"):
        return False
    bucket, key = _s3_parts(uri)
    key_by_name = {
        "init.out": keys.init_out,
        "validate.out": keys.validate_out,
        "tf/plan.out": keys.plan_out,
        "drift.json": keys.drift_json,
        "tfsec.json": keys.tfsec_json,
        "tfsec.output": keys.tfsec_output,
        "infracost.json": keys.infracost_json,
        "infracost.output": keys.infracost_output,
        "plan.tfplan": keys.plan_tfplan,
        "plan.tfplan.sha256": keys.plan_sha256,
        "plan-metadata.json": keys.plan_metadata,
    }
    if bucket == tmp_bucket and name in key_by_name and key == key_by_name[name]:
        return True
    if bucket == done_bucket and key == f"{execution_id}/done" and name == "done":
        return True
    return False


def _s3_parts(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://"):
        raise ValueError("invalid s3 uri")
    bucket, key = uri[5:].split("/", 1)
    if not bucket or not key:
        raise ValueError("invalid s3 uri")
    return bucket, key
