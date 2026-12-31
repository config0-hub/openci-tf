# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render intent confirmation comments."""
from __future__ import annotations

import json
import re

from src.domain.formatters.artifacts import extract_plan_summary
from src.domain.formatters.command_text import bound_command_line, sanitize_command_line
from src.domain.formatters.tfsec_findings import _strip_ansi
from src.domain.intent.models import FolderPlanPin, IntentGateFailure, IntentRecord


def intent_failure_comment(action: str, failures: list[IntentGateFailure]) -> str:
    lines = [f"## tf {action} refused", ""]
    for failure in failures:
        if failure.folder:
            lines.append(f"- `{failure.folder}`: {failure.message}")
        else:
            lines.append(f"- {failure.message}")
    return "\n".join(lines)


def intent_json_block(record: IntentRecord) -> str:
    """Machine-readable fenced JSON block for the intent comment.

    Automation parses the confirm token out of this block instead of scraping
    prose. ``pipeline`` and ``step`` are ``null`` for non-pipeline intents.
    """
    if not record.intent_id:
        raise ValueError("intent record has no intent_id; cannot render the intent JSON block")
    payload = {
        "intent_id": record.intent_id,
        "confirm_token": record.token,
        "expires_at": record.expires_at,
        "pipeline": record.pipeline,
        "step": record.step_index,
    }
    return f"```json\n{json.dumps(payload)}\n```"


def intent_plan_summary(pin: FolderPlanPin, state_location: str, output: str) -> str:
    """Show only the plan totals, never arbitrary resource names or values."""
    state = bound_command_line(sanitize_command_line(state_location))
    lines = [
        f"- `{pin.folder}`: pinned plan from execution `{pin.source_run_id}`",
        f"  - AWS account `{pin.account_id}`",
        f"  - State target `{state}`",
    ]
    clean = _strip_ansi(output)
    # Quoted values and resource diffs can contain summary-like text.
    summaries = [line for line in clean.splitlines() if line.startswith(
        ("Plan: ", "No changes.", "No changes to infrastructure")
    )]
    counts = extract_plan_summary(summaries[0]) if len(summaries) == 1 else None
    if not counts or any(len(n) > 12 for n in counts.values()):
        lines.append("  - **Warning** — change counts unknown. Check the saved plan for deletions and replacements.")
    else:
        lines.append(f"  - {counts['add']} to add, {counts['change']} to change, {counts['destroy']} to destroy")
        if int(counts["destroy"]):
            warning = "This plan deletes resources. The destroy count includes any replacements."
            if re.search(r"^\s*# .+ (?:must|will) be replaced\s*$", clean, re.MULTILINE):
                warning = "This plan includes resource replacement. The destroy count includes replaced resources."
            lines.append(f"  - **Warning** — {warning}")
    return "\n".join(lines)


def intent_success_comment(
    record: IntentRecord, *, plan_summaries: list[str], warning: str = ""
) -> str:
    lines = [f"## tf {record.action} intent created", "", f"Pinned commit `{record.commit_hash}`", ""]
    lines.extend(plan_summaries)
    lines.append("")
    if warning:
        lines.extend([warning, ""])
    lines.append(f"To proceed within 10 min: `tf {record.action} confirm {record.token}`")
    lines.append("")
    lines.append(intent_json_block(record))
    return "\n".join(lines)
