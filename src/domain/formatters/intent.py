# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render intent confirmation comments."""
from __future__ import annotations

import json
import re

from src.domain.engine.plan_summary import PlanTotals, read_plan_totals
from src.domain.formatters.artifacts import extract_plan_summary
from src.domain.formatters.command_text import bound_command_line, sanitize_command_line
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.formatters.outcome_text import actors_line
from src.domain.formatters.tfsec_findings import _strip_ansi
from src.domain.intent.models import FolderPlanPin, IntentGateFailure, IntentRecord

# The intent handler puts its bounded command context above this comment.
_COMMAND_CONTEXT_CHARS = 1_000
_MAX_INTENT_CHARS = _MAX_COMMENT_CHARS - _COMMAND_CONTEXT_CHARS
_WARNING = "  - **Warning** — "
# Explanations that repeat for every folder. A shortened prompt gives them once, in its notice.
_UNKNOWN_COUNT_ADVICE = " Check the saved plan for deletions and replacements."
_REMOVAL_ADVICE = " The destroy count includes any replacements."
_REPLACEMENT_ADVICE = " A replacement counts as one add and one destroy."
_SHORTENED_NOTICE = (
    "> [!IMPORTANT]\n"
    "> **This review is shortened to fit the GitHub comment limit.** Destroy counts include "
    "replacements. A replacement counts as one add and one destroy. Where change counts are "
    "unknown, check the saved plan for deletions and replacements."
)
_TITLES_NOTICE = " Titles of earlier pull requests are left out. Open their links to read them."
# The title is the code span right after the link. The warning cleans backticks out of it.
_EARLIER_PR_TITLE = re.compile(r"^(> - \[PR #\d+\]\([^)\n]*\)) `[^`\n]*`", re.MULTILINE)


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


def _removal_warning(totals: PlanTotals) -> str:
    """Separate deletions from replacements when the plan lists every change."""
    if not totals.complete:
        return f"This plan deletes resources.{_REMOVAL_ADVICE}"
    parts = [f"{verb} {count} resource{'' if count == 1 else 's'}"
             for verb, count in (("deletes", totals.deleted), ("replaces", totals.replaced)) if count]
    both = _REPLACEMENT_ADVICE if totals.replaced else ""
    return f"This plan {' and '.join(parts)}.{both}"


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
        lines.append(f"{_WARNING}change counts unknown.{_UNKNOWN_COUNT_ADVICE}")
    else:
        # An import changes the state, so the prompt names it as the plan does.
        imported = f"{counts['import']} to import, " if "import" in counts else ""
        lines.append(f"  - {imported}{counts['add']} to add, {counts['change']} to change, {counts['destroy']} to destroy")
        if int(counts["destroy"]):
            lines.append(f"{_WARNING}{_removal_warning(read_plan_totals(clean))}")
    return "\n".join(lines)


def _without_advice(summary: str) -> str:
    """Drop the explanation that ends a folder warning. The warning itself stays."""
    for advice in (_UNKNOWN_COUNT_ADVICE, _REMOVAL_ADVICE, _REPLACEMENT_ADVICE):
        summary = summary.removesuffix(advice)
    return summary


def _intent_comment(record: IntentRecord, plan_summaries: list[str], warning: str, notice: str = "") -> str:
    lines = [f"## tf {record.action} intent created", "", f"Pinned commit `{record.commit_hash}`", ""]
    if requested := actors_line({"requested_by": record.requested_by}):
        lines.extend([requested, ""])
    if notice:
        lines.extend([notice, ""])
    lines.extend(plan_summaries)
    lines.append("")
    if warning:
        lines.extend([warning, ""])
    lines.append(f"To proceed within 10 min: `tf {record.action} confirm {record.token}`")
    lines.append("")
    lines.append(intent_json_block(record))
    return "\n".join(lines)


def intent_success_comment(
    record: IntentRecord, *, plan_summaries: list[str], warning: str = ""
) -> str:
    """Render the prompt within the comment limit, so no later cut reaches the command or the JSON.

    A prompt that is too long gives repeated advice once, then leaves out the titles of earlier
    pull requests. The largest supported request then fits with every state target in place.
    """
    body = _intent_comment(record, plan_summaries, warning)
    if len(body) <= _MAX_INTENT_CHARS:
        return body
    summaries = [_without_advice(summary) for summary in plan_summaries]
    body = _intent_comment(record, summaries, warning, _SHORTENED_NOTICE)
    if len(body) <= _MAX_INTENT_CHARS:
        return body
    untitled = _EARLIER_PR_TITLE.sub(r"\1", warning)
    return _intent_comment(record, summaries, untitled, _SHORTENED_NOTICE + _TITLES_NOTICE)
