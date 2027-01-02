# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded terminal messages from engine step output before PR or state payloads."""
from __future__ import annotations

import json
import re

from src.core.terminal_evidence import (
    redact_and_bound_terminal_evidence,
    sanitize_captured_output,
)

# Done-marker top-level errors collapsed by ``_marker_error`` before step output is surfaced.
_GENERIC_MARKER_ERRORS = frozenset({"engine execution failed"})


def _sanitize_terminal_line(line: str) -> str:
    redacted = redact_and_bound_terminal_evidence(line)
    if not isinstance(redacted, str):
        raise TypeError("terminal error redactor must return a string")
    return redacted


_CURL_PROGRESS_RE = re.compile(r"^\s*\d+\s+\d+.*--:--:--")
_NOISE_PREFIXES = ("% Total", "Dload", "Upload", "Speed", "Current")
_ACTIONABLE_RE = re.compile(r"(?i)(failed|fatal|not found|not set|permission denied|exit code)")
_CREDENTIAL_PREFIXES = ("ExpiredToken:", "ExpiredTokenException")
_AWS_XML_ERROR_RE = re.compile(
    r"<Error>\s*<Code>([A-Za-z0-9]+)</Code>\s*"
    r"(?:<Message>([^<]*)</Message>)?"
)
_AWS_XML_KNOWN_CODE_MESSAGES = {"SlowDown": "Please reduce your request rate."}


def _bounded_aws_xml_error(line: str) -> str | None:
    """Recognize S3-style XML errors without copying bucket, account, or the raw document."""
    if "<Code>" not in line or "</Code>" not in line:
        return None
    match = _AWS_XML_ERROR_RE.search(line)
    if match is None:
        return None
    code = match.group(1)
    fixed_message = _AWS_XML_KNOWN_CODE_MESSAGES.get(code)
    if fixed_message is not None:
        return _sanitize_terminal_line(f"{code}: {fixed_message}")
    return _sanitize_terminal_line(code)


def _is_noise_line(line: str) -> bool:
    stripped = line.strip()
    if stripped in {"", "***"}:
        return True
    if _CURL_PROGRESS_RE.match(stripped):
        return True
    if stripped.startswith(_NOISE_PREFIXES):
        return True
    return stripped.startswith("{") and stripped.endswith("}")


def _first_terraform_error_block(lines: list[str]) -> list[str]:
    """Collect lines for the first ``Error:`` paragraph, stopping at unrelated provisioner noise."""
    start = next((index for index, line in enumerate(lines) if line.startswith("Error: ")), None)
    if start is None:
        return []
    block: list[str] = []
    for index in range(start, len(lines)):
        line = lines[index]
        if index > start:
            if not line.strip():
                break
            if line.startswith("Error: "):
                break
            lowered = line.strip().lower()
            if lowered.startswith("local-exec:") or lowered.startswith("provisioner "):
                break
        block.append(line)
    return block


def _message_from_error_block(block: list[str]) -> str:
    """Within one Terraform error, prefer the provider continuation that names AccessDenied."""
    for line in reversed(block):
        stripped = line.strip()
        if not stripped:
            continue
        if "AccessDenied" in stripped and not stripped.lower().startswith("local-exec:"):
            return stripped
    return block[0].strip()


def bounded_step_output_message(output: str, *, exit_code: int | None = None) -> str | None:
    """Return one safe terminal message from redacted step stdout, or an exit-code fallback."""
    lines = sanitize_captured_output(output).splitlines()
    if block := _first_terraform_error_block(lines):
        return _sanitize_terminal_line(_message_from_error_block(block))
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped or _is_noise_line(stripped):
            continue
        if aws := _bounded_aws_xml_error(stripped):
            return aws
        if stripped.startswith(_CREDENTIAL_PREFIXES) or stripped.startswith("Error:"):
            return _sanitize_terminal_line(stripped)
    for line in reversed(lines):
        stripped = line.strip()
        if stripped and not _is_noise_line(stripped) and _ACTIONABLE_RE.search(stripped):
            return _sanitize_terminal_line(stripped)
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return f"step failed with exit code {exit_code}"
    return None


def lambda_task_error_fields(error: object) -> tuple[str | None, str | None]:
    """Read ``errorMessage`` and ``errorType`` from a Lambda or Step Functions error object."""
    if not isinstance(error, dict):
        return None, None
    error_type = error.get("Error")
    if not isinstance(error_type, str):
        error_type = error.get("errorType")
    message: str | None = None
    cause = error.get("Cause") or error.get("cause")
    if isinstance(cause, str) and cause.strip():
        text = cause.strip()
        if text.startswith("{"):
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                message = text
            else:
                if isinstance(payload, dict):
                    raw = payload.get("errorMessage")
                    if isinstance(raw, str) and raw.strip():
                        message = raw.strip()
                    nested_type = payload.get("errorType")
                    if isinstance(nested_type, str) and nested_type.strip():
                        error_type = nested_type.strip()
        else:
            message = text
    if not isinstance(error_type, str):
        error_type = None
    return message, error_type


_LOST_SUBMISSION_ERROR_TYPES = frozenset({"EngineAckError", "ConnectionClosedError"})
_ENGINE_ACK_UNKNOWN = "engine submission outcome unknown"


def submission_outcome_unknown(*, error_type: str | None, message: str | None) -> bool:
    """True when dispatch ended before a trustworthy engine acknowledgement."""
    if error_type == "EngineAckError":
        return message == _ENGINE_ACK_UNKNOWN
    if error_type == "ConnectionClosedError":
        return True
    return False


def structured_step_failure(step: object) -> dict[str, object] | None:
    """Step Functions-safe evidence when a done-marker step failed."""
    if not isinstance(step, dict) or step.get("status") != "failed":
        return None
    exit_code = step.get("exit_code")
    message: str | None = None
    output = step.get("output")
    if isinstance(output, str) and output.strip():
        code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
        message = bounded_step_output_message(output, exit_code=code)
    elif isinstance(exit_code, int) and not isinstance(exit_code, bool):
        message = f"step failed with exit code {exit_code}"
    if message is None:
        return None
    bounded = _sanitize_terminal_line(message)
    payload: dict[str, object] = {"message": bounded}
    step_name = step.get("step_name")
    if isinstance(step_name, str) and step_name:
        payload["step_name"] = step_name
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        payload["exit_code"] = exit_code
    return payload


def probe_terminal_error(*, error: object, step_failure: object) -> str | None:
    """Prefer bounded step evidence when the done marker only carried a generic classification."""
    resolved: str | None = None
    if isinstance(error, str) and error.strip():
        resolved = error.strip()
    message: str | None = None
    if isinstance(step_failure, dict):
        raw = step_failure.get("message")
        if isinstance(raw, str) and raw.strip():
            message = raw.strip()
    if message and (resolved is None or resolved in _GENERIC_MARKER_ERRORS):
        return message
    return resolved