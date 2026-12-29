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
        if pre_submit is not None:
            pre_submit()
        submitted_at = time.time()
        try:
            ack = submit(payload)
        except (ClientError, RuntimeError) as error:
            # The caller retries preparation on expiry text. At dispatch only an
            # explicit rejection of the first request proves it never started.
            if not has_credential_expiry_signature(str(error)):
                raise
            if (
                isinstance(error, ClientError)
                and error.operation_name in {"Invoke", "StartExecution"}
                and error.response["Error"]["Code"] in {"ExpiredToken", "ExpiredTokenException"}
                and not error.response.get("ResponseMetadata", {}).get("RetryAttempts")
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
