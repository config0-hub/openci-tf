# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded terminal messages from engine step output before PR or state payloads."""
from __future__ import annotations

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


def _is_noise_line(line: str) -> bool:
    stripped = line.strip()
    if stripped in {"", "***"}:
        return True
    if _CURL_PROGRESS_RE.match(stripped):
        return True
    if stripped.startswith(_NOISE_PREFIXES):
        return True
    return stripped.startswith("{") and stripped.endswith("}")


def bounded_step_output_message(output: str, *, exit_code: int | None = None) -> str | None:
    """Return one safe terminal message from redacted step stdout, or an exit-code fallback."""
    lines = sanitize_captured_output(output).splitlines()
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Error:") or "AccessDenied" in stripped:
            return _sanitize_terminal_line(stripped)
    for line in reversed(lines):
        stripped = line.strip()
        if stripped and not _is_noise_line(stripped) and _ACTIONABLE_RE.search(stripped):
            return _sanitize_terminal_line(stripped)
    for line in reversed(lines):
        stripped = line.strip()
        if stripped and not _is_noise_line(stripped):
            return _sanitize_terminal_line(stripped)
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return f"step failed with exit code {exit_code}"
    return None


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