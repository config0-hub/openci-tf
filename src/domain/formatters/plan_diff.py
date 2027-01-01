# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Show Terraform and OpenTofu plan text inside a GitHub ``diff`` fence.

GitHub colors a line by its first character only, and both CLIs indent their signs. Each
line gets a two character gutter that GitHub colors. The native line follows unchanged, so
its indentation and its own sign stay readable. Text the gutter cannot place stays neutral.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_ADD, _REMOVE, _CHANGE, _NEUTRAL = "+ ", "- ", "! ", "  "
_SECTION = re.compile(
    r"(?:Terraform|OpenTofu) will perform the following actions:"
    r"|(?:Terraform|OpenTofu) detected the following changes made outside of (?:Terraform|OpenTofu)\b.*"
    r"|Changes to Outputs:"
)
_ACTIONS_TITLE = re.compile(r"(?:Terraform|OpenTofu) will perform the following actions:")
_HEADING = re.compile(r" {1,2}# [^(\s].*")
_SIGNED = re.compile(r"( *)(-/\+|\+/-|<=|[+\-~.]) ")
# Destroying first or last is the same risk, so neither replacement order is shown as an addition.
_SIGN_GUTTER = {"+": _ADD, "-": _REMOVE, "~": _CHANGE, "-/+": _REMOVE, "+/-": _REMOVE}
_HEADING_GUTTER = (
    (_REMOVE, re.compile(r".* (?:will be destroyed|must be replaced|will be replaced\b.*)")),
    (_ADD, re.compile(r".* will be created")),
    (_CHANGE, re.compile(r".* will be updated in-place")),
)
_HEREDOC_START = re.compile(r"<<[-~]?EOT$")
_HEREDOC_END = re.compile(r" *EOT(?:$|,| )")
_PROGRESS = re.compile(
    r"\S.*: (?:Refreshing(?: state)?\.\.\.|Reading\.\.\.|Still reading\.\.\.|Read complete after |Preparing import\.\.\.).*"
    r"|(?:Acquiring|Releasing) state lock\. .*"
)
_LEGEND = re.compile(r"(?:Terraform|OpenTofu) used the selected providers to generate the following execution")
# The closing advice names a local plan file and a local apply. Neither works from a pull request.
_LOCAL_ADVICE = re.compile(r"Saved the plan to: |To perform exactly these actions, |Note: You didn't use the -out option ")
_RULE = re.compile(r"[─-]{20,}")
TOTALS = re.compile(r"Plan: \d|No changes\.")


@dataclass
class _Segment:
    """One resource with its heading, or the text between resources."""

    gutter: str = _NEUTRAL
    resource: bool = False
    totals: bool = False
    lines: list[str] = field(default_factory=list)

    @property
    def size(self) -> int:
        return sum(len(line) + 1 for line in self.lines)


@dataclass(frozen=True)
class PlanDiff:
    """The fence body. ``omitted`` says in words what a size limit left out."""

    text: str
    omitted: str = ""

    @property
    def line_count(self) -> int:
        return self.text.count("\n") + 1 if self.text else 0


def without_noise(text: str) -> str:
    """Drop progress, the symbol legend and local apply advice. Warnings and outputs stay."""
    kept: list[str] = []
    skip_to_blank = False
    for line in text.splitlines():
        if skip_to_blank:
            skip_to_blank = bool(line.strip())
            continue
        if _LEGEND.match(line) or _LOCAL_ADVICE.match(line):
            skip_to_blank = True
            continue
        if _PROGRESS.fullmatch(line) or _RULE.fullmatch(line):
            continue
        if line.strip() or (kept and kept[-1].strip()):
            kept.append(line.rstrip())
    return "\n".join(kept).strip("\n")


def _heading_gutter(line: str) -> str:
    return next((gutter for gutter, pattern in _HEADING_GUTTER if pattern.fullmatch(line)), _NEUTRAL)


class _Gutter:
    """Follow sections and heredocs, because file contents can look like plan signs."""

    def __init__(self) -> None:
        self.in_section = False
        self._reading = False
        # Column of the sign on the line that opened the heredoc, and whether it was an update.
        self._heredoc: tuple[int, bool] | None = None

    def for_line(self, line: str) -> str:
        signed = _SIGNED.match(line)
        if self._heredoc is not None:
            column, updated = self._heredoc
            if _HEREDOC_END.match(line) and len(line) - len(line.lstrip()) <= column + 2:
                self._heredoc = None
                return _NEUTRAL
            # Inside an update the CLI prints its own sign in exactly one column.
            if updated and signed and len(signed.group(1)) == column + 4:
                return _SIGN_GUTTER.get(signed.group(2), _NEUTRAL) if signed.group(2) in "+-" else _NEUTRAL
            return _NEUTRAL
        if _SECTION.fullmatch(line):
            self.in_section, self._reading = True, False
            return _NEUTRAL
        # OpenTofu prints the closing brace of a forgotten resource without its indentation.
        if line and not line.startswith((" ", "-/+ ", "+/- ", "}")):
            self.in_section = False
        if not self.in_section:
            return _NEUTRAL
        if _HEREDOC_START.search(line):
            indent = len(signed.group(1)) if signed else max(0, len(line) - len(line.lstrip()) - 2)
            self._heredoc = (indent, bool(signed and signed.group(2) == "~"))
        if _HEADING.fullmatch(line):
            self._reading = line.endswith(" will be read during apply")
            return _heading_gutter(line)
        if self._reading:
            # A data source read shows plus signs, but it creates nothing.
            return _NEUTRAL
        return _SIGN_GUTTER.get(signed.group(2), _NEUTRAL) if signed else _NEUTRAL

    @property
    def structural(self) -> bool:
        return self.in_section and self._heredoc is None


def _segments(text: str) -> list[_Segment]:
    segments = [_Segment()]
    gutter = _Gutter()
    for line in text.splitlines():
        was_structural = gutter.structural
        prefix = gutter.for_line(line)
        if _ACTIONS_TITLE.fullmatch(line):
            continue
        if was_structural and _HEADING.fullmatch(line):
            segments.append(_Segment(gutter=prefix, resource=True))
        elif TOTALS.match(line):
            segments.append(_Segment(totals=True))
        elif (segments[-1].resource and not gutter.in_section) or (segments[-1].totals and line):
            segments.append(_Segment())
        segments[-1].lines.append(f"{prefix}{line}".rstrip())
    return [segment for segment in segments if segment.lines]


def _clip(segment: _Segment, room: int) -> _Segment:
    """Keep the first whole lines of one segment and say how many are missing."""
    note_room = 60
    kept: list[str] = []
    for line in segment.lines:
        if len(line) + 1 > room - note_room:
            break
        kept.append(line)
        room -= len(line) + 1
    missing = len(segment.lines) - len(kept)
    what = "of this resource " if segment.resource else ""
    return _Segment(segment.gutter, segment.resource, segment.totals, [*kept, f"{_NEUTRAL}... {missing} more lines {what}not shown"])


def _omitted_text(omitted: list[_Segment]) -> str:
    names = {_REMOVE: "deleted or replaced", _CHANGE: "updated", _ADD: "created", _NEUTRAL: "other"}
    counts = {gutter: sum(1 for item in omitted if item.resource and item.gutter == gutter) for gutter in names}
    parts = [f"{count} {names[gutter]}" for gutter, count in counts.items() if count]
    total = sum(counts.values())
    if parts:
        return f"Not shown: {total} {'resource' if total == 1 else 'resources'} ({', '.join(parts)})."
    return "Not shown: part of the plan text." if omitted else ""


def plan_diff(text: str, *, max_chars: int) -> PlanDiff:
    """Return the gutter view. Over the limit, totals and deletions come before the rest."""
    segments = _segments(without_noise(text))
    if sum(segment.size for segment in segments) <= max_chars:
        return PlanDiff("\n".join(line for segment in segments for line in segment.lines).strip("\n"))

    def rank(segment: _Segment) -> int:
        if segment.totals:
            return 0
        if segment.resource:
            return 1 if segment.gutter == _REMOVE else 3
        return 2

    room = max_chars
    shown: list[_Segment] = []
    omitted: list[_Segment] = []
    clipped = False
    for segment in sorted(segments, key=rank):
        # Later resources still fit after one large one, unless it is a deletion. Those are clipped.
        if segment.size <= room:
            shown.append(segment)
            room -= segment.size
            continue
        shorter = _clip(segment, min(room, max(400, max_chars // 4)) if segment.resource else room)
        if rank(segment) < 3 and len(shorter.lines) > 1:
            clipped = True
            shown.append(shorter)
            room -= shorter.size
        else:
            omitted.append(segment)
    note = _omitted_text(omitted)
    if clipped:
        note = f"{note} Long entries are cut short.".strip()
    return PlanDiff("\n".join(line for segment in shown for line in segment.lines).strip("\n"), note)
