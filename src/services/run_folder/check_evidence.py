# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Verify the runner's decision before Collect commits, and on manifest replay."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from src.domain.engine.artifact_limits import MAX_BINARY_PLAN_BYTES, MAX_PLAN_METADATA_BYTES
from src.domain.engine.checks import MAX_CHECKS_JSON_BYTES, blocks_mutation, parse_plan_checks
from src.domain.engine.plan_artifacts import validate_plan_artifact_metadata
from src.domain.engine.run_artifact_layout import RunArtifactLayout
from src.platform.aws import s3


@dataclass(frozen=True)
class CheckEvidence:
    checks: list[dict[str, str]]
    entry: dict | None = None
    metadata: dict | None = None

    def failure(self) -> str | None:
        if not blocks_mutation(self.checks):
            return None
        if any(check["status"] == "deny" for check in self.checks):
            return "Saved plan denied by repository rules."
        return "Saved plan checks failed."


def _broken(commit: str) -> CheckEvidence:
    return CheckEvidence([{
        "kind": "opa", "name": "openci.checks", "status": "error", "rules_commit": commit,
        "message": "Saved plan check evidence is missing or invalid.",
    }])


def _read(event: dict, bucket: str, layout: RunArtifactLayout, pin: tuple[str, str]) -> CheckEvidence:
    keys = layout.folder_keys
    destroy = event["action"] == "plan_destroy"
    metadata_key = keys.destroy_plan_metadata if destroy else keys.plan_metadata
    metadata = s3.get_bounded_json(bucket, metadata_key, MAX_PLAN_METADATA_BYTES)
    if not metadata:
        raise ValueError("missing plan metadata")
    validate_plan_artifact_metadata(
        metadata=metadata, bucket=bucket, repo_name=event["repo_name"], run_id=event["run_id"],
        commit_hash=event["commit_hash"], account_id=event["account_id"], folder=event["folder"],
        action=event["action"], pr_number=layout.pr_number, pointer_type=layout.pointer_type,
    )
    # Failed manifests have no binary entry. Check the actual saved object too.
    body = s3.get_object_bytes(bucket, keys.checks_json, MAX_CHECKS_JSON_BYTES)
    info = s3.head_object(bucket, keys.checks_json)
    if not body or not info or info.get("content_type") != "application/json" or info.get("content_length") != len(body):
        raise ValueError("missing or invalid checks.json")
    digest = hashlib.sha256(body).hexdigest()
    if info.get("checksum_sha256") not in (None, digest):
        raise ValueError("checks.json checksum mismatch")
    checks = parse_plan_checks(body, metadata=metadata, rules_commit=pin[0], rules_tree=pin[1])
    plan = s3.get_object_bytes(bucket, keys.destroy_plan_tfplan if destroy else keys.plan_tfplan, MAX_BINARY_PLAN_BYTES)
    if not plan or hashlib.sha256(plan).hexdigest() != metadata["sha256"]:
        raise ValueError("saved plan checksum mismatch")
    return CheckEvidence(checks, {
        "name": "checks.json", "s3_uri": f"s3://{bucket}/{keys.checks_json}", "size": len(body),
        "content_type": "application/json", "checksum": digest, "expires_at": metadata["expires_at"],
    }, metadata)


def read_check_evidence(
    event: dict, bucket: str, layout: RunArtifactLayout, pin: tuple[str, str] | None,
    *, committed: dict | None = None,
) -> CheckEvidence | None:
    if committed is not None:
        if (committed.get("rules_commit"), committed.get("rules_tree")) != (pin or (None, None)):
            raise ValueError("committed manifest rules mismatch")
    if pin is None:
        return None
    if committed is not None and not any(e["name"] == "checks.json" for e in committed["entries"]):
        return _broken(pin[0])
    try:
        evidence = _read(event, bucket, layout, pin)
    except (ValueError, TypeError, RecursionError):
        return _broken(pin[0])
    if committed is not None and evidence.entry not in committed["entries"]:
        return _broken(pin[0])
    return evidence
