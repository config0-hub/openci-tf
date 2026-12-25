# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""tfsec artifact rendering: JSON findings to bounded markdown sections."""

from __future__ import annotations

import json
import re
from typing import Any


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])", "", text)


def _artifact_skipped(text: str, reason: str) -> bool:
    if not text:
        return True
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    return payload.get("skipped") is True and payload.get("reason") == reason


def _valid_tfsec_findings(findings: Any) -> list[dict[str, Any]] | None:
    if not isinstance(findings, list):
        return None
    if not findings:
        return []
    validated: list[dict[str, Any]] = []
    for item in findings:
        if not isinstance(item, dict):
            return None
        severity = item.get("severity")
        if not isinstance(severity, str) or not severity.strip():
            return None
        validated.append(item)
    return validated


def _tfsec_findings_list(payload: dict[str, Any]) -> list[Any] | None:
    if "results" in payload:
        findings = payload["results"]
    elif "findings" in payload:
        findings = payload["findings"]
    else:
        return None
    if not isinstance(findings, list):
        return None
    return findings


def tfsec_summary_line(text: str) -> tuple[str, int | None]:
    """Return report security severity and finding count when the JSON is valid."""
    if not text or not text.strip():
        return "unknown", None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return "unknown", None
    if not isinstance(payload, dict) or not payload or payload.get("skipped"):
        return "unknown", None
    findings = _tfsec_findings_list(payload)
    if findings is None:
        return "unknown", None
    validated = _valid_tfsec_findings(findings)
    if validated is None:
        return "unknown", None
    if not validated:
        return "clean", 0
    severities = {str(item.get("severity", "")).upper() for item in validated}
    if "CRITICAL" in severities:
        return "critical", len(validated)
    if "HIGH" in severities:
        return "high", len(validated)
    if "MEDIUM" in severities:
        return "medium", len(validated)
    if "LOW" in severities:
        return "low", len(validated)
    return "unknown", None
