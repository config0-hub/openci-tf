# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Single-shot done-marker probe for the explicit Step Functions poll loop."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from botocore.exceptions import ClientError, ConnectionError, HTTPClientError

from src.core.logging import get_logger
from src.core.errors import (
    DoneMarkerTooLargeError,
    MalformedResultError,
    TriggerMismatchError,
)
from src.core.models import DEFAULT_POLL_SECONDS
from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.deadlines import deadline_epoch
from src.domain.engine.artifact_limits import MAX_DONE_MARKER_BYTES
from src.core.mutation_execution_target import normalize_mutation_execution_target
from src.domain.engine.result import (
    bound_poll_done_payload,
    bound_step_metadata,
    has_credential_expiry_signature,
    parse_result,
)
from src.domain.engine.step_terminal import structured_step_failure
from src.platform.aws import engine
from src.platform.aws.s3 import ObjectTooLargeError, get_bounded_json_with_meta

logger = get_logger(__name__)

_CLOCK_SKEW = timedelta(seconds=5)
_WAKE_ROW_MARGIN_SECONDS = 300


@dataclass(frozen=True)
class ProbeInput:
    """Validated execution identity and deadline for one bounded probe."""

    exec_id: str
    attempt: int
    submitted_at: float
    baseline_version_id: str | None
    plan_metadata_uri: str | None
    codebuild_build_id: str | None
    execution_target: str
    deadline_at: float
    poll_seconds: int

    @classmethod
    def from_event(cls, event: dict[str, Any]) -> "ProbeInput":
        prepared = event.get("result")
        if isinstance(prepared, dict) and isinstance(prepared.get("exec_id"), str):
            source = prepared
        elif isinstance(event.get("exec_id"), str):
            source = event
        else:
            raise ValueError("probe requires a prepared execution result")

        exec_id = source.get("exec_id")
        if not isinstance(exec_id, str) or not exec_id:
            raise ValueError("probe exec_id must be a non-empty string")
        previous_probe = event.get("probe")
        previous_build_id = None
        if (
            isinstance(previous_probe, dict)
            and previous_probe.get("exec_id") == exec_id
        ):
            previous_build_id = _optional_string(previous_probe.get("codebuild_build_id"))
        return cls(
            exec_id=exec_id,
            attempt=int(source["attempt"]),
            submitted_at=float(source["submitted_at"]),
            baseline_version_id=_optional_string(source.get("done_baseline_version_id")),
            plan_metadata_uri=_optional_string(source.get("plan_metadata_uri")),
            codebuild_build_id=previous_build_id
            or _optional_string(source.get("codebuild_build_id")),
            execution_target=normalize_mutation_execution_target(source.get("execution_target")),
            deadline_at=float(deadline_epoch(event["deadline_at"])),
            poll_seconds=(event.get("folder_config") or {}).get("poll_seconds", DEFAULT_POLL_SECONDS),
        )


def _optional_string(value: object) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_stale_marker(
    *,
    last_modified: datetime,
    submitted_at: float,
    baseline_version_id: str | None,
    current_version_id: str | None,
) -> bool:
    if baseline_version_id is not None and current_version_id is not None and baseline_version_id == current_version_id:
        return True
    submitted = datetime.fromtimestamp(submitted_at, tz=timezone.utc)
    return _aware_utc(last_modified) < submitted - _CLOCK_SKEW


def _stale_note(
    *,
    last_modified: datetime,
    submitted_at: float,
    baseline_version_id: str | None,
    current_version_id: str | None,
) -> str:
    return (
        f"version={current_version_id or 'null'} baseline={baseline_version_id or 'null'} "
        f"last_modified={_aware_utc(last_modified).isoformat()} submitted_at={submitted_at}"
    )


def _load_done_marker(bucket: str, key: str) -> tuple[dict | None, dict | None]:
    try:
        return get_bounded_json_with_meta(bucket, key, MAX_DONE_MARKER_BYTES)
    except ObjectTooLargeError as error:
        raise DoneMarkerTooLargeError(str(error)) from error
    except (ValueError, TypeError) as error:
        raise MalformedResultError(str(error)) from error


def _resolve_codebuild_build_id(exec_id: str, existing: str | None) -> str | None:
    if existing is not None:
        return existing
    project_name = os.environ.get("ENGINE_CODEBUILD_PROJECT_NAME", "")
    if not project_name:
        return None
    return engine.resolve_codebuild_build_id(project_name, exec_id, max_attempts=1)


def _pending(probe: ProbeInput, *, reason: str, codebuild_build_id: str | None) -> dict[str, Any]:
    poll_seconds = probe.poll_seconds
    if poll_seconds > DEFAULT_POLL_SECONDS and time.time() + poll_seconds >= probe.deadline_at:
        # A long wait would end after the deadline, where the default may still fit.
        poll_seconds = DEFAULT_POLL_SECONDS
    payload: dict[str, Any] = {
        "probe_status": "pending",
        "exec_id": probe.exec_id,
        "attempt": probe.attempt,
        "submitted_at": probe.submitted_at,
        "pending_reason": reason,
        # WaitForWake reads these two. DynamoDB takes a number as text.
        "poll_seconds": poll_seconds,
        "wake_expire_ttl": str(int(probe.deadline_at) + _WAKE_ROW_MARGIN_SECONDS),
    }
    if codebuild_build_id is not None:
        payload["codebuild_build_id"] = codebuild_build_id
    return payload


def _expired(probe: ProbeInput) -> dict[str, Any]:
    return {
        "probe_status": "expired",
        "exec_id": probe.exec_id,
        "attempt": probe.attempt,
        "submitted_at": probe.submitted_at,
        "credential_expired": False,
        "failure_reason": f"done marker deadline exceeded for {probe.exec_id}",
    }


def handler(event: dict[str, Any], _context: object) -> dict[str, Any]:
    """Perform one S3 observation; never sleep or loop inside Lambda."""
    probe = ProbeInput.from_event(event)
    logger.info("poll_done handler invoked", extra={"exec_id": probe.exec_id, "attempt": probe.attempt})
    if time.time() >= probe.deadline_at:
        return _expired(probe)

    codebuild_build_id = None
    if probe.execution_target == "codebuild":
        codebuild_build_id = _resolve_codebuild_build_id(probe.exec_id, probe.codebuild_build_id)
    try:
        marker, meta = _load_done_marker(
            os.environ["DONE_BUCKET_NAME"], f"{probe.exec_id}/done"
        )
    except ClientError as error:
        if has_credential_expiry_signature(str(error)):
            # Only the observer lost access. The accepted execution may still finish.
            return _pending(probe, reason="observer_credentials_expired", codebuild_build_id=codebuild_build_id)
        raise
    except (ConnectionError, HTTPClientError):
        return _pending(probe, reason="marker_unreachable", codebuild_build_id=codebuild_build_id)

    if marker is None or meta is None:
        return _pending(probe, reason="marker_absent", codebuild_build_id=codebuild_build_id)

    current_version_id = _optional_string(meta.get("version_id"))
    last_modified = meta["last_modified"]
    if _is_stale_marker(
        last_modified=last_modified,
        submitted_at=probe.submitted_at,
        baseline_version_id=probe.baseline_version_id,
        current_version_id=current_version_id,
    ):
        return _pending(
            probe,
            reason=_stale_note(
                last_modified=last_modified,
                submitted_at=probe.submitted_at,
                baseline_version_id=probe.baseline_version_id,
                current_version_id=current_version_id,
            ),
            codebuild_build_id=codebuild_build_id,
        )

    try:
        result = parse_result(marker, probe.exec_id)
    except TriggerMismatchError:
        return _pending(probe, reason="trigger_mismatch", codebuild_build_id=codebuild_build_id)

    pointers = {"done": f"s3://{os.environ['DONE_BUCKET_NAME']}/{probe.exec_id}/done"}
    if probe.plan_metadata_uri is not None:
        pointers["plan_metadata"] = probe.plan_metadata_uri
    terminal_error = redact_and_bound_terminal_evidence(result.error)
    if terminal_error is not None and not isinstance(terminal_error, str):
        raise TypeError("done-marker terminal error must be a string")
    payload: dict[str, Any] = {
        "exec_id": probe.exec_id,
        "attempt": probe.attempt,
        "submitted_at": probe.submitted_at,
        "succeeded": result.succeeded,
        "error": terminal_error,
        "credential_expired": result.credential_expired,
        "steps": bound_step_metadata(result.steps),
        "pointers": pointers,
    }
    if codebuild_build_id is not None:
        payload["codebuild_build_id"] = codebuild_build_id
    if result.succeeded:
        payload["step_failure"] = None
    elif result.steps:
        payload["step_failure"] = structured_step_failure(result.steps[-1])
    else:
        payload["step_failure"] = None
    bounded = bound_poll_done_payload(payload)
    bounded["probe_status"] = "complete" if result.succeeded else "terminal"
    logger.info("poll_done handler completed", extra={"exec_id": probe.exec_id, "status_code": bounded["probe_status"]})
    return bounded
