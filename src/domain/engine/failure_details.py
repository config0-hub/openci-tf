# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read the error, its resource and its place in the code from Terraform or OpenTofu output."""
from __future__ import annotations

import re

from src.core.terminal_evidence import (
    MAX_TERMINAL_EVIDENCE_ITEMS,
    redact_and_bound_terminal_evidence,
    sanitize_captured_output,
)
from src.domain.engine.plan_details import redact_plan_text
from src.domain.engine.plan_summary import public_address

_RESOURCE = re.compile(r"  with (.+),")
# The place can also be "<value for var.name>". That is not a file.
_PLACE = re.compile(r"  on ([^<\s].*?) line (\d{1,7})(?:, in .+)?:")


def _safe(lines: list[str]) -> str:
    return str(redact_and_bound_terminal_evidence(redact_plan_text(" ".join(lines))))


def _paragraphs(lines: list[str]) -> list[list[str]]:
    paragraphs: list[list[str]] = [[]]
    for line in lines:
        if line.strip():
            paragraphs[-1].append(line)
        elif paragraphs[-1]:
            paragraphs.append([])
    return [paragraph for paragraph in paragraphs if paragraph]


def _read_error(lines: list[str]) -> dict[str, object]:
    title, *rest = _paragraphs(lines)
    summary = _safe([title[0].removeprefix("Error: "), *title[1:]])
    details: dict[str, object] = {"summary": summary}
    for paragraph in rest:
        if not paragraph[0].startswith(("  with ", "  on ")):
            # A provisioner error repeats the command and its output.
            if not paragraph[0].startswith(" ") and "provisioner error" not in summary:
                details["detail"] = _safe(paragraph)
            break
        for line in paragraph:
            if resource := _RESOURCE.fullmatch(line):
                details.setdefault("address", public_address(resource[1]))
            elif place := _PLACE.fullmatch(line):
                details.setdefault("file", str(redact_and_bound_terminal_evidence(place[1])))
                details.setdefault("line", int(place[2]))
    return details


def parse_failure_details(text: str) -> dict[str, object] | None:
    """Return the printed errors, or None when none is printed.

    The fields of the first error that names a file, else of the first error, are at the top level.
    ``errors`` lists them all when there are more, up to a limit. ``error_count`` is always exact.
    """
    # The whole text comes first. An empty line inside a key would split it over two paragraphs.
    lines = sanitize_captured_output(text).split("\n")
    # An error starts after an empty line. Output that an error repeats usually does not.
    starts = [
        index for index, line in enumerate(lines)
        if line.startswith("Error: ") and (index == 0 or not lines[index - 1].strip())
    ]
    errors = [_read_error(lines[start:end]) for start, end in zip(starts, [*starts[1:], len(lines)])]
    if not errors:
        return None
    errors.sort(key=lambda error: "file" not in error)
    details = {**errors[0], "error_count": len(errors)}
    if len(errors) > 1:
        details["errors"] = errors[:MAX_TERMINAL_EVIDENCE_ITEMS]
    return details
