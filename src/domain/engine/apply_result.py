# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read what an apply or destroy really did from the output Terraform and OpenTofu print.

Nothing here comes from the plan. A change that started and has no printed result
is uncertain, because the provider may have finished it.
"""
from __future__ import annotations

import json
import re

from src.domain.engine.artifact_limits import MAX_RESOURCE_CHANGES_BYTES
from src.domain.engine.plan_summary import public_address

_KEY = r'(?:\[(?:"(?:[^"\\]|\\.)*"|\d+)\])?'
# A provisioner line has "(local-exec)" after the address, so it never matches.
_ADDRESS = rf"(?P<address>[^\W\d][\w-]*{_KEY}(?:\.[^\W\d][\w-]*{_KEY})+(?: \(deposed object \w+\))?)"
_STARTED = re.compile(rf"{_ADDRESS}: (?P<verb>Creating|Modifying|Destroying)\.\.\.(?: \[id=.*\])?")
_COMPLETED = re.compile(
    rf"{_ADDRESS}: (?P<verb>Creation|Modifications|Destruction) complete after \S+(?: \[id=.*\])?"
)
_TOTALS = re.compile(
    r"Apply complete! Resources: (?:\d+ imported, )?(\d{1,12}) added, (\d{1,12}) changed, "
    r"(\d{1,12}) destroyed(?:, \d+ forgotten)?\."
)
_FAILED_ADDRESS = re.compile(r"  with (.+),")
_ACTIONS = {
    "Creating": "create", "Creation": "create",
    "Modifying": "update", "Modifications": "update",
    "Destroying": "delete", "Destruction": "delete",
}
_ORDER = ("failed", "uncertain", "completed")


def _totals(lines: list[str]) -> dict[str, int] | None:
    """Errors and outputs repeat text that the run does not control, so they establish no totals."""
    end = lines.index("Outputs:") if "Outputs:" in lines else len(lines)
    found = [match for line in lines[:end] if (match := _TOTALS.fullmatch(line))]
    if len(found) != 1 or any(line.startswith("Error: ") for line in lines[:end]):
        return None
    return {name: int(value) for name, value in zip(("add", "change", "destroy"), found[0].groups())}


def parse_apply_result(text: str) -> dict[str, object] | None:
    """Return the folder row value, or None when the output proves nothing about the changes."""
    lines = text.split("\n")
    # Errors, totals and outputs follow the last change. Warnings can come before the first.
    end = next(
        (index for index, line in enumerate(lines)
         if line.startswith(("Error: ", "Apply complete!")) or line == "Outputs:"),
        len(lines),
    )
    states: dict[tuple[str, str], str] = {}
    for line in lines[:end]:
        if match := _STARTED.fullmatch(line):
            states[match["address"], _ACTIONS[match["verb"]]] = "uncertain"
        elif match := _COMPLETED.fullmatch(line):
            states[match["address"], _ACTIONS[match["verb"]]] = "completed"
    has_error = any(line.startswith("Error: ") for line in lines[end:])
    totals = _totals(lines)
    if totals is None and not states and not has_error:
        return None
    failed = {match[1] for line in lines[end:] if (match := _FAILED_ADDRESS.fullmatch(line))} if has_error else set()
    completed = dict.fromkeys(("create", "update", "delete"), 0)
    operations = []
    for (address, action), status in states.items():
        if status == "completed":
            completed[action] += 1
        elif address in failed:
            status = "failed"
        operations.append({"address": public_address(address), "action": action, "status": status})
    # What went wrong comes first, so a cut list still shows it.
    operations.sort(key=lambda item: _ORDER.index(item["status"]))
    result: dict[str, object] = {"completed": completed}
    if totals is not None:
        result["totals"] = totals
    size = 2
    for index, operation in enumerate(operations):
        size += len(json.dumps(operation, separators=(",", ":")).encode("utf-8")) + 1
        if size > MAX_RESOURCE_CHANGES_BYTES:
            result["operations_truncated"] = True
            operations = operations[:index]
            break
    result["operations"] = operations
    return result
