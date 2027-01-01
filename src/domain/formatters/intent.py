# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render intent confirmation comments."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from src.domain.formatters.artifacts import extract_plan_summary
from src.domain.formatters.command_text import bound_command_line, sanitize_command_line
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.formatters.outcome_text import MAX_LISTED_RESOURCES, PlanFacts, actors_line, inline_code, outline_facts
from src.domain.formatters.tfsec_findings import _strip_ansi
from src.domain.github.comment_object_id import format_intent_marker
from src.domain.intent.models import FolderPlanPin, IntentGateFailure, IntentRecord

_SHORTENED = "> [!IMPORTANT]\n> **This review is shortened to fit the GitHub comment limit.** "
_NAMES_NOTICE = (
    "The names of the resources to delete or replace are left out. Open the plan of each folder to read them."
)
_TITLES_NOTICE = " Titles of earlier pull requests are left out. Open their links to read them."
# What is left of a folder warning in the shortest prompt. The notice at the top explains it.
_CHECK_PLAN = "check its plan."
_CHECK_NOTICE = " Where a folder says to check its plan, the totals do not show every deletion and replacement."
# The title is the code span right after the link. The warning cleans backticks out of it.
_EARLIER_PR_TITLE = re.compile(r"^(> - \[PR #\d+\]\([^)\n]*\)) `[^`\n]*`", re.MULTILINE)


@dataclass(frozen=True)
class FolderReview:
    """What the prompt says about one folder: what the plan changes, and what exactly is pinned."""

    folder: str
    account_id: str
    words: str
    warning: str
    names: tuple[str, ...]
    plan_run: str
    state: str

    def lines(self, *, names: bool = True, pin: bool = False, brief: bool = False) -> list[str]:
        mark = "⚠️ " if self.warning or self.names else ""
        lines = [f"- {mark}`{self.folder}` in account `{self.account_id}`: **{self.words}**"]
        if self.warning:
            lines.append(f"  - **Warning:** {_CHECK_PLAN if brief else self.warning}")
        if names:
            lines += self.names
        if pin:
            lines.append(f"  - Plan from run `{self.plan_run}`, state target `{self.state}`")
        return lines

    def pin_lines(self) -> list[str]:
        return [
            f"- `{self.folder}`: pinned plan from run `{self.plan_run}`",
            f"  - AWS account `{self.account_id}`",
            f"  - State target `{self.state}`",
        ]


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


def _review_words(facts: PlanFacts, output: str) -> tuple[str, str]:
    """Return the totals and a warning. Deletions and replacements are apart only when the text proves both."""
    clean = _strip_ansi(output)
    # Quoted values and resource diffs can contain summary-like text.
    printed = [line for line in clean.splitlines() if line.startswith("Plan: ")]
    counts = extract_plan_summary(printed[0]) if len(printed) == 1 else None
    if not facts.known:
        return "change totals unknown", "Open the plan and check it for deletions and replacements."
    words = facts.words()
    imports = (counts or {}).get("import")
    if imports and imports.strip("0") and "to import" not in words:
        words = f"{words}, {imports} to import"
    if facts.destructive and not facts.complete:
        return words, "The plan text does not name every deletion. Open the plan and check it."
    return words, ""


def _review_names(facts: PlanFacts) -> tuple[str, ...]:
    """Name what goes away, only when the plan proves the whole list."""
    if not facts.complete:
        return ()
    lines = []
    for action, title in (("delete", "To delete"), ("replace", "To replace")):
        found = [inline_code(change["address"]) for change in facts.removals if change["action"] == action]
        if found:
            more = f" and {len(found) - MAX_LISTED_RESOURCES} more in the plan" if len(found) > MAX_LISTED_RESOURCES else ""
            lines.append(f"  - {title}: {', '.join(found[:MAX_LISTED_RESOURCES])}{more}")
    return tuple(lines)


def folder_review(pin: FolderPlanPin, state_location: str, output: str) -> FolderReview:
    """Read the pinned plan text. Only totals and public resource names leave it, never a value."""
    facts = outline_facts(output)
    words, warning = _review_words(facts, output)
    return FolderReview(
        folder=pin.folder, account_id=pin.account_id, words=words, warning=warning, names=_review_names(facts),
        plan_run=pin.source_run_id, state=bound_command_line(sanitize_command_line(state_location)),
    )


def _title(record: IntentRecord) -> str:
    target = inline_code(record.folders[0]) if len(record.folders) == 1 else f"{len(record.folders)} folders"
    if record.pipeline:
        of = f" of {record.step_count}" if record.step_count else ""
        target = f"pipeline {inline_code(record.pipeline)} step {record.step_index}{of}, {target}"
    return f"## Confirm this {record.action}: {target}"


def _prompt(
    record: IntentRecord, reviews: list[FolderReview], warning: str, request: str, *,
    notice: str = "", names: bool = True, pins_apart: bool = True, brief: bool = False,
) -> str:
    expires = datetime.fromtimestamp(record.expires_at, timezone.utc)
    actors = actors_line({"requested_by": record.requested_by})
    changes = [line for review in reviews for line in review.lines(names=names, pin=not pins_apart, brief=brief)]
    pins = [f"- Pinned commit: `{record.commit_hash}`", *([request] if request else [])]
    if pins_apart:
        pins += [line for review in reviews for line in review.pin_lines()]
    parts = [
        f"{_title(record)}\n{format_intent_marker(record.action, record.token)}",
        notice,
        "\n".join(changes),
        warning,
        f"**To confirm, post this command before {expires:%Y-%m-%d %H:%M:%S} UTC:**",
        f"```\ntf {record.action} confirm {record.token}\n```",
        " ".join(part for part in (actors, f"Commit `{record.commit_hash[:7]}`.") if part),
        "<details>\n<summary>Pinned plans and state</summary>\n\n" + "\n".join(pins) + "\n\n</details>",
        intent_json_block(record),
    ]
    return "\n\n".join(part for part in parts if part)


def intent_success_comment(
    record: IntentRecord, *, reviews: list[FolderReview], warning: str = "", request: str = ""
) -> str:
    """Render the prompt within the comment limit, so no later cut reaches the command or the JSON.

    A prompt that is too long first loses the resource names, then gives each pin next to its folder, and
    then leaves out the titles of earlier pull requests. Last, each folder warning gets short and the notice
    explains it once. Every count, warning and state target stays.
    """
    body = _prompt(record, reviews, warning, request)
    if len(body) <= _MAX_COMMENT_CHARS:
        return body
    notice = _SHORTENED + _NAMES_NOTICE
    untitled = _EARLIER_PR_TITLE.sub(r"\1", warning)
    for earlier, pins_apart, brief, said in (
        (warning, True, False, notice),
        (warning, False, False, notice),
        (untitled, False, False, notice + _TITLES_NOTICE),
        (untitled, False, True, notice + _TITLES_NOTICE + _CHECK_NOTICE),
    ):
        body = _prompt(
            record, reviews, earlier, request, notice=said, names=False, pins_apart=pins_apart, brief=brief
        )
        if len(body) <= _MAX_COMMENT_CHARS:
            break
    return body
