# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Testable atomic package preparation and engine submission sequence."""

from __future__ import annotations

import json
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from src.core.errors import EngineAckError
from src.domain.engine.byte_budget import check_payload_size
from src.domain.engine.result import has_credential_expiry_signature


def _submit_with_init_backoff(
    payload: dict[str, Any],
    submit: Callable[[dict[str, Any]], object],
    pre_submit: Callable[[], None] | None,
) -> tuple[object, float]:
    # Match the run-folder Lambda throttle policy (ProbeDone). Only a rejected
    # read Invoke is safe to repeat. Mutations use StartExecution.
    delays = iter((1, 2, 4))
    while True:
        if pre_submit is not None:
            pre_submit()
        submitted_at = time.time()
        try:
            return submit(payload), submitted_at
        except ClientError as error:
            metadata = error.response.get("ResponseMetadata", {})
            if (
                error.operation_name != "Invoke"
                or error.response.get("Error", {}).get("Code") != "TooManyRequestsException"
                or metadata.get("HTTPStatusCode") != 429
                or metadata.get("RetryAttempts") != 0
            ):
                raise
            delay = next(delays, None)
            if delay is None:
                raise
            if pre_submit is not None:
                pre_submit()
            time.sleep(delay)


def prepare_and_submit(
    *,
    payload: dict[str, Any],
    secrets: dict[str, str],
    encrypt: Callable[[str], str],
    package: Callable[[str], str],
    upload: Callable[[str], None],
    submit: Callable[[dict[str, Any]], object],
    pre_submit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Encrypt and upload before the final checked engine-submission boundary."""
    check_payload_size(json.dumps(payload, separators=(",", ":")).encode())
    fd, plain = tempfile.mkstemp(prefix="openci-tf-secrets-", suffix=".json")
    encrypted = archive = None
    try:
        with open(fd, "w", closefd=True) as handle:
            json.dump(secrets, handle)
        encrypted = encrypt(plain)
        archive = package(encrypted)  # package must write secrets.enc.json
        upload(archive)
        try:
            ack, submitted_at = _submit_with_init_backoff(payload, submit, pre_submit)
        except (ClientError, RuntimeError) as error:
            # The caller retries preparation on expiry text. Only an explicit
            # rejection with no ambiguous earlier send can authorize that retry.
            if not has_credential_expiry_signature(str(error)):
                raise
            if (
                isinstance(error, ClientError)
                and error.operation_name in {"Invoke", "StartExecution"}
                and error.response["Error"]["Code"] in {"ExpiredToken", "ExpiredTokenException"}
                and not error.response.get("ResponseMetadata", {}).get("RetryAttempts")
                and (
                    error.operation_name != "Invoke"
                    or error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) < 500
                )
            ):
                raise
            raise EngineAckError("engine submission outcome unknown") from None
        result: dict[str, Any] = {"payload": payload, "submitted_at": submitted_at}
        if isinstance(ack, dict):
            for key in ("engine_execution_arn", "codebuild_build_id"):
                if key in ack:
                    result[key] = ack[key]
        return result
    finally:
        # A warm Lambda keeps /tmp, so nothing of one folder may stay behind.
        for path in (plain, encrypted, archive):
            if path is not None:
                Path(path).unlink(missing_ok=True)
