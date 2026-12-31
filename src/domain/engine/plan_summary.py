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
# State bookkeeping that creates, changes and destroys nothing.
_STATE_ONLY = re.compile(
    r".+ (?:has moved to .+|will be imported|will be removed from the \w+ state but will not be destroyed"
    r"|will no longer be managed by \w+, but will not be destroyed)"
)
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


@dataclass
class _Headings:
    changes: list[dict[str, str]] = field(default_factory=list)
    found: bool = False
    unrecognized: bool = False


def _public_address(address: str) -> str:
    """Hide string instance keys when the shared redactor would alter the address."""
    address = _DEPOSED.sub("", address)
    if redact_and_bound_terminal_evidence(address) == address:
        return address
    return str(redact_and_bound_terminal_evidence(_STRING_KEY.sub('["***"]', address)))


def _read_headings(lines: list[str]) -> _Headings:
    headings = _Headings()
    for line in lines:
        match = _HEADING.fullmatch(line)
        if not match:
            continue
        headings.found = True
        text = match.group(1)
        if _STATE_ONLY.fullmatch(text):
            continue
        for action, pattern in _ACTIONS:
            if resource := pattern.fullmatch(text):
                headings.changes.append({"address": _public_address(resource.group(1)), "action": action})
                break
        else:
            headings.unrecognized = True
    return headings


def _bounded(changes: list[dict[str, str]]) -> list[dict[str, str]]:
    size = 2
    for index, change in enumerate(changes):
        size += len(json.dumps(change, separators=(",", ":")).encode("utf-8")) + 1
        if size > MAX_RESOURCE_CHANGES_BYTES:
            return changes[:index]
    return changes


def parse_plan_summary(text: str) -> PlanSummary:
    """Summarize one complete plan without ANSI colors. Ambiguous text gives no result."""
    lines = text.splitlines()
    results = [index for index, line in enumerate(lines) if line.startswith(("Plan: ", "No changes."))]
    if len(results) != 1:
        return PlanSummary()
    end = results[0]
    if lines[end].startswith("No changes."):
        return PlanSummary(counts=(0, 0, 0), resource_changes=[])
    totals = _TOTALS.match(lines[end])
    if not totals:
        return PlanSummary()
    add, change, destroy = (int(value) for value in totals.groups())
    # An earlier section can report changes made outside Terraform. Those are not planned.
    start = next((index for index in range(end) if _SECTION.fullmatch(lines[index])), None)
    headings = _read_headings(lines[start + 1:end]) if start is not None else _Headings()
    if not (add or change or destroy) and (headings.found or not _ALL_ZERO_TOTALS.fullmatch(lines[end])):
        # Moves, imports and forgets are work to apply that these totals cannot show.
        return PlanSummary()
    counts = (add, change, destroy)
    actions = [item["action"] for item in headings.changes]
    replaced = actions.count("replace")
    listed = (actions.count("create") + replaced, actions.count("update"), actions.count("delete") + replaced)
    if any(seen > total for seen, total in zip(listed, counts)) or (start is None and any(counts)):
        return PlanSummary(counts=counts)
    kept = _bounded(headings.changes)
    return PlanSummary(
        counts=counts,
        resource_changes=kept,
        truncated=len(kept) < len(actions) or headings.unrecognized or listed != counts,
    )
