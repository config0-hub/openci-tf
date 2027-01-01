# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read totals and resource actions from the plan text Terraform and OpenTofu print.

Attribute values, outputs and warnings can repeat any of these phrases, but the
CLIs always indent them. Only unindented totals and resource headings count.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.artifact_limits import MAX_RESOURCE_CHANGES_BYTES

_TOTALS = re.compile(
    r"Plan: (?:\d+ to import, )?(\d{1,12}) to add, (\d{1,12}) to change, (\d{1,12}) to destroy\b"
)
_ALL_ZERO_TOTALS = re.compile(r"Plan: 0 to add, 0 to change, 0 to destroy\.?")
_SECTION = re.compile(r"(?:Terraform|OpenTofu) will perform the following actions:")
# Indented by two spaces, or one for a Terraform forget. A second line in parentheses is a reason.
_HEADING = re.compile(r" {1,2}# ([^(\s].*)")
_ACTIONS = (
    ("create", re.compile(r"(.+) will be created")),
    ("update", re.compile(r"(.+) will be updated in-place")),
    ("delete", re.compile(r"(.+) will be destroyed")),
    ("replace", re.compile(r"(.+) is tainted, so (?:it )?must be replaced")),
    ("replace", re.compile(r"(.+) (?:must be replaced|will be replaced\b.*)")),
    ("read", re.compile(r"(.+) will be read during apply")),
)
# State bookkeeping that creates, changes and destroys nothing. The totals cannot show it.
_STATE_ACTIONS = (
    ("move", re.compile(r".+ has moved to (.+)")),
    ("import", re.compile(r"(.+) will be imported")),
    ("forget", re.compile(
        r"(.+) will (?:be removed from the \w+ state but|no longer be managed by \w+, but) will not be destroyed"
    )),
)
STATE_ONLY_ACTIONS = frozenset(action for action, _ in _STATE_ACTIONS)
DESTRUCTIVE_ACTIONS = frozenset({"delete", "replace"})
_DEPOSED = re.compile(r" \(deposed object \w+\)$")
_STRING_KEY = re.compile(r'\["(?:[^"\\]|\\.)*"\]')


@dataclass(frozen=True)
class PlanSummary:
    """Totals are None when the text does not establish them. That is never zero."""

    counts: tuple[int, int, int] | None = None
    resource_changes: list[dict[str, str]] | None = None
    truncated: bool = False

    def registry_fields(self) -> dict[str, object]:
        """Return the optional folder row fields. An unknown value has no field."""
        fields: dict[str, object] = {}
        if self.counts is not None:
            fields["plan_counts"] = dict(zip(("add", "change", "destroy"), self.counts))
        if self.resource_changes is not None:
            fields["resource_changes"] = self.resource_changes
            if self.truncated:
                fields["resource_changes_truncated"] = True
        return fields


@dataclass(frozen=True)
class PlanTotals:
    """Printed totals, and how many headings delete or replace. Holds no name or value.

    ``complete`` says that every heading was recognized and that they add up to the totals.
    """

    counts: tuple[int, int, int] | None = None
    deleted: int = 0
    replaced: int = 0
    complete: bool = False


@dataclass
class _Headings:
    # Action and raw address, as printed.
    changes: list[tuple[str, str]] = field(default_factory=list)
    found: bool = False
    unrecognized: bool = False

    def count(self, action: str) -> int:
        return sum(1 for found, _ in self.changes if found == action)

    def listed(self) -> tuple[int, int, int]:
        """Return what the headings add up to, in the order of the printed totals."""
        replaced = self.count("replace")
        return self.count("create") + replaced, self.count("update"), self.count("delete") + replaced


def public_address(address: str) -> str:
    """Hide string instance keys when the shared redactor would alter the address."""
    address = _DEPOSED.sub("", address)
    if redact_and_bound_terminal_evidence(address) == address:
        return address
    return str(redact_and_bound_terminal_evidence(_STRING_KEY.sub('["***"]', address)))


def read_heading(line: str) -> tuple[str, str] | None:
    """Return the action and the raw address of a resource heading, or None for other lines.

    The action is empty when the wording is not recognized.
    """
    match = _HEADING.fullmatch(line)
    if not match:
        return None
    for action, pattern in (*_STATE_ACTIONS, *_ACTIONS):
        if resource := pattern.fullmatch(match.group(1)):
            return action, resource.group(1)
    return "", match.group(1)


def planned_lines(lines: list[str]) -> list[str] | None:
    """Return the lines of the planned actions. None when the text does not show one result."""
    end = _result_index(lines)
    if end is None:
        return None
    if lines[end].startswith("No changes."):
        return []
    start = _section_start(lines, end)
    return None if start is None else lines[start + 1:end]


def _result_index(lines: list[str]) -> int | None:
    results = [index for index, line in enumerate(lines) if line.startswith(("Plan: ", "No changes."))]
    return results[0] if len(results) == 1 else None


def _section_start(lines: list[str], end: int) -> int | None:
    # An earlier section can report changes made outside Terraform. Those are not planned.
    return next((index for index in range(end) if _SECTION.fullmatch(lines[index])), None)


def _read_headings(lines: list[str]) -> _Headings:
    headings = _Headings()
    for line in lines:
        heading = read_heading(line)
        if heading is None:
            continue
        headings.found = True
        action, address = heading
        if not action:
            headings.unrecognized = True
        elif action not in STATE_ONLY_ACTIONS:
            headings.changes.append((action, address))
    return headings


def _bounded(changes: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep what fits, deletions and replacements first. The kept changes stay in plan order."""
    kept: list[int] = []
    size = 2
    for index in sorted(range(len(changes)), key=lambda item: changes[item]["action"] not in DESTRUCTIVE_ACTIONS):
        cost = len(json.dumps(changes[index], separators=(",", ":")).encode("utf-8")) + 1
        if size + cost <= MAX_RESOURCE_CHANGES_BYTES:
            size += cost
            kept.append(index)
    return [changes[index] for index in sorted(kept)]


def _read_result(text: str) -> tuple[tuple[int, int, int] | None, _Headings | None]:
    """Return the totals and the headings of one complete plan. Headings that do not fit them are None."""
    lines = text.splitlines()
    end = _result_index(lines)
    if end is None:
        return None, None
    if lines[end].startswith("No changes."):
        return (0, 0, 0), _Headings()
    totals = _TOTALS.match(lines[end])
    if not totals:
        return None, None
    add, change, destroy = (int(value) for value in totals.groups())
    start = _section_start(lines, end)
    headings = _read_headings(lines[start + 1:end]) if start is not None else _Headings()
    if not (add or change or destroy) and (headings.found or not _ALL_ZERO_TOTALS.fullmatch(lines[end])):
        # Moves, imports and forgets are work to apply that these totals cannot show.
        return None, None
    counts = (add, change, destroy)
    if any(seen > total for seen, total in zip(headings.listed(), counts)) or (start is None and any(counts)):
        return counts, None
    return counts, headings


def read_plan_totals(text: str) -> PlanTotals:
    """Count what one plan does, without reading a resource body or masking a value.

    This is for callers that show numbers only. It is far cheaper than the full details.
    """
    counts, headings = _read_result(text)
    if headings is None:
        return PlanTotals(counts)
    return PlanTotals(
        counts, headings.count("delete"), headings.count("replace"),
        complete=not headings.unrecognized and headings.listed() == counts,
    )


def parse_plan_summary(text: str) -> PlanSummary:
    """Summarize one complete plan without ANSI colors. Ambiguous text gives no result."""
    counts, headings = _read_result(text)
    if headings is None:
        return PlanSummary(counts=counts)
    changes = [{"address": public_address(address), "action": action} for action, address in headings.changes]
    kept = _bounded(changes)
    return PlanSummary(
        counts=counts,
        resource_changes=kept,
        truncated=len(kept) < len(changes) or headings.unrecognized or headings.listed() != counts,
    )
