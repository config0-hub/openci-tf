# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Warn that another, unmerged pull request last applied to the same Terraform state."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from src.core.terminal_evidence import redact_output_text
from src.domain.formatters.command_text import sanitize_command_line

_MAX_TITLE_CHARS = 120
_CUT_MARK = "…"
# Markup inside one word. Cleaning turns it into a space, which would split a secret in two.
_MARKUP_IN_WORD_RE = re.compile(r"<!--.*?-->|(?<=[^\s=:`])`+(?=[^\s=:`])")
_BIDI_CHARS_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\ufeff]")
_PR_TRACKING_RE = re.compile(r":::pr-\d+::", re.IGNORECASE)
_TITLE_SPOOF_RE = re.compile(
    r"(?:</details>|To proceed within|\btf\s+(?:apply|destroy)\s+confirm\b|openci-tf:(?:intent|mutation-run)\b)",
    re.IGNORECASE,
)
_PR_STATE_TEXT = {
    "open": "Open, not merged.",
    "closed": "Closed without merging.",
    "unknown": "Merge status could not be checked, so it may be merged by now.",
}
_PR_STATE_BRIEF = {
    "open": "Open, not merged",
    "closed": "Closed without merging",
    "unknown": "Merge status could not be checked",
}


@dataclass(frozen=True)
class UnmergedApply:
    """The earlier pull request. ``unknown`` means GitHub did not say whether it merged."""

    pr_number: int
    applied_at: int
    pr_state: Literal["open", "closed", "unknown"]
    title: str | None = None
    author: str | None = None

    def registry_field(self, checked_at: int) -> dict[str, Any]:
        """Return the folder row field the console shows. Absent details have no key."""
        field: dict[str, Any] = {
            "pr_number": self.pr_number,
            "applied_at": self.applied_at,
            "pr_state": self.pr_state,
            "checked_at": checked_at,
        }
        if self.title:
            field["title"] = _title_line(self.title)
        if self.author:
            field["author"] = _one_line(self.author)
        return field


@dataclass(frozen=True)
class UnmergedApplyFinding:
    """One affected folder. ``destroys`` is None when the plan totals are unknown."""

    folder: str
    apply: UnmergedApply
    destroys: int | None


def _clean(text: str) -> str:
    """Make GitHub text safe inside one code span: no line, marker, backtick or hidden character."""
    printable = "".join(character if character.isprintable() else " " for character in text)
    # The shared cleaner drops backticks last, which could join the halves of a marker.
    return sanitize_command_line(printable.replace("`", " ")).replace("\\|", "|")


def _cut(line: str) -> str:
    return line if len(line) <= _MAX_TITLE_CHARS else f"{line[:_MAX_TITLE_CHARS]}{_CUT_MARK}"


def _one_line(text: str) -> str:
    return _cut(_clean(text))


def _adds_no_text(line: str, allowed: str) -> bool:
    """Say whether ``allowed`` holds every letter and digit of ``line``, in the same order."""
    rest = iter(allowed)
    return all(character in rest for character in line if character.isalnum())


def _title_spoiled(title: str) -> bool:
    """Say whether a pull request title tries to forge comment structure or tracking syntax."""
    return bool(
        _BIDI_CHARS_RE.search(title)
        or _PR_TRACKING_RE.search(title)
        or _TITLE_SPOOF_RE.search(title)
    )


def _title_line(title: str) -> str:
    """Return the title as one line. Redact before the cut, which could leave part of a secret."""
    if _title_spoiled(title):
        return "***"
    # Redact before cleaning can split a secret, and again after it joins a label to its value.
    whole_words = _MARKUP_IN_WORD_RE.sub("\u200b", title).replace("`", " ")
    line = _BIDI_CHARS_RE.sub("", redact_output_text(_clean(redact_output_text(whole_words))))
    # Markup next to a label can still hide a secret above. Show none of a title that leaks one.
    # The same title without markup or hidden characters inside a word, where a secret is whole again.
    visible = "".join(character for character in title if character.isprintable() or character.isspace())
    joined = " ".join(_MARKUP_IN_WORD_RE.sub("", visible).replace("`", " ").splitlines())
    allowed = (
        _clean(redact_output_text(title)), redact_output_text(_clean(title)), redact_output_text(joined),
    )
    return _cut(line) if all(_adds_no_text(line, text) for text in allowed) else "***"


def mask_stored_title(stored: str) -> str:
    """Mask a stored title again. It can be older than the rule that hides its secret."""
    title = stored.removesuffix(_CUT_MARK)
    # Without the mark, the start of a secret at the cut stands at the end, where the redactor looks for it.
    line = _title_line(title)
    return line if title == stored else _cut(line.removesuffix(_CUT_MARK) + _CUT_MARK)


def _folder_applied_lines(findings: list[UnmergedApplyFinding]) -> list[str]:
    lines = []
    for finding in sorted(findings, key=lambda row: (row.apply.pr_number, row.folder)):
        applied = datetime.fromtimestamp(finding.apply.applied_at, timezone.utc)
        lines.append(f"- `{_one_line(finding.folder)}` applied {applied:%Y-%m-%d %H:%M} UTC")
    return lines


def _count_lines(findings: list[UnmergedApplyFinding]) -> list[str]:
    """Say what the plans of the listed folders destroy, and that no other folder is counted."""
    known = [(finding.folder, finding.destroys) for finding in findings if finding.destroys is not None]
    destroys = sum(count for _, count in known)
    unknown = len(findings) - len(known)
    lines = []
    if destroys:
        if len(known) == 1:
            count = f"The plan for `{_one_line(known[0][0])}` counts {destroys} to destroy"
        else:
            covered = f"{len(known)} of the {len(findings)}" if unknown else f"the {len(findings)}"
            count = f"The plans for {covered} affected folders listed above count {destroys} to destroy in total"
        lines.append(
            f"{count}, replacements included. This count leaves out any folder that is not listed "
            "in this notice. Check whether any deletion belongs to the earlier pull request."
        )
    if unknown:
        folders = "folder" if unknown == 1 else "folders"
        lines.append(
            f"The change count is unknown for {unknown} affected {folders} listed above. "
            "Check the plan for deletions and replacements."
        )
    return lines


def unmerged_apply_intent_details(findings: list[UnmergedApplyFinding]) -> str:
    """Per-folder apply times and counts for the collapsed block on intent confirmation."""
    if not findings:
        return ""
    return "\n".join([*_folder_applied_lines(findings), *_count_lines(findings)])


def unmerged_apply_warning(
    repo_name: str, findings: list[UnmergedApplyFinding], action: str, *, brief: bool = False,
) -> str:
    """Return one Markdown alert for the affected folders, or an empty string."""
    if not findings:
        return ""
    if brief:
        return _brief_warning(repo_name, findings)
    if action in {"destroy", "plan_destroy"}:
        # Merging protects nothing here: a destroy plan removes what the state holds.
        risk = (
            "If confirmed, a destroy can remove resources from the earlier pull request, "
            "even after that pull request is merged."
        )
        advice = "Review the planned deletions. Do not confirm the destroy if those resources should stay."
    else:
        risk = "If this branch lacks those changes, this plan can remove or revert them."
        advice = (
            "Review the earlier pull request. If its changes should stay, merge them, update this "
            "branch and plan again."
        )
    by_pr: dict[int, list[UnmergedApplyFinding]] = {}
    for finding in findings:
        by_pr.setdefault(finding.apply.pr_number, []).append(finding)
    certain = any(finding.apply.pr_state != "unknown" for finding in findings)
    lines = [
        "[!WARNING]",
        "**Another pull request applied to this Terraform state and "
        f"{'is not merged' if certain else 'may not be merged'}**",
        "",
    ]
    for pr_number, group in by_pr.items():
        earlier = group[0].apply
        title = f" `{_title_line(earlier.title)}`" if earlier.title and _title_line(earlier.title) else ""
        author = (
            f", PR author `{_one_line(earlier.author)}`"
            if earlier.author and _one_line(earlier.author)
            else ""
        )
        lines.append(
            f"- [PR #{pr_number}](https://github.com/{repo_name}/pull/{pr_number})"
            f"{title}{author}. {_PR_STATE_TEXT[earlier.pr_state]}"
        )
        for finding in group:
            applied = datetime.fromtimestamp(finding.apply.applied_at, timezone.utc)
            lines.append(f"  - `{_one_line(finding.folder)}` applied {applied:%Y-%m-%d %H:%M} UTC")
    lines += [
        "",
        risk,
        *_count_lines(findings),
        "",
        f"{advice} This notice blocks nothing. The PR author is not necessarily "
        "the person who applied.",
    ]
    return "\n".join(f"> {line}".rstrip() for line in lines)


def _brief_warning(repo_name: str, findings: list[UnmergedApplyFinding]) -> str:
    by_pr: dict[int, list[UnmergedApplyFinding]] = {}
    for finding in findings:
        by_pr.setdefault(finding.apply.pr_number, []).append(finding)
    certain = any(finding.apply.pr_state != "unknown" for finding in findings)
    lines = [
        "[!WARNING]",
        "**Another pull request applied to this Terraform state and "
        f"{'is not merged' if certain else 'may not be merged'}**",
        "",
    ]
    for pr_number, group in by_pr.items():
        earlier = group[0].apply
        lines.append(
            f"- [PR #{pr_number}](https://github.com/{repo_name}/pull/{pr_number}) — "
            f"{_PR_STATE_BRIEF[earlier.pr_state]}"
        )
    return "\n".join(lines)