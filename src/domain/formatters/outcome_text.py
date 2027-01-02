# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Say in words what a plan would do and what an apply or destroy did.

Each sentence comes from evidence that the caller passes in. Missing evidence reads as
unknown. It never reads as zero, and never as success.
"""

from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from src.core.terminal_evidence import MAX_TERMINAL_EVIDENCE_ITEMS
from src.domain.engine.plan_details import read_masked_details, redact_plan_text
from src.domain.engine.plan_summary import (
    DESTRUCTIVE_ACTIONS,
    planned_lines,
    public_address,
    read_heading,
    read_plan_totals,
)
from src.domain.formatters.command_text import redact_confirm_token, sanitize_command_line
from src.domain.formatters.tfsec_findings import _strip_ansi
from src.domain.run.limits import MAX_FOLDERS_PER_REQUEST
from src.domain.run.request import GITHUB_LOGIN

MAX_LISTED_RESOURCES = 10
MAX_INLINE_CHARS = 200
_OUTPUTS_ONLY = re.compile(
    r"^You can apply this plan to save these new output values to the (?:Terraform|OpenTofu)$", re.MULTILINE
)
_REJECTED = "[artifact rejected:"
_ORDER_TEXT = {
    "delete_then_create": "deleted first, then created again",
    "create_then_delete": "created first, then the old one is deleted",
}
_STATE_WORDS = (("import", "to import"), ("move", "to move"), ("forget", "to drop from state without deleting"))


def inline_code(value: object) -> str:
    """Return untrusted text as one code span, without lines, markers or backticks."""
    text = "".join(character if character.isprintable() else " " for character in str(value))
    line = sanitize_command_line(redact_confirm_token(text).replace("`", " ")).replace("\\|", "|")
    return f"`{line[:MAX_INLINE_CHARS]}{'…' if len(line) > MAX_INLINE_CHARS else ''}`" if line else "`(blank)`"


@dataclass(frozen=True)
class PlanFacts:
    """What one plan text proves. ``changes`` lists every change only when ``complete``.

    A change that deletes nothing has only its action, because only removals are named.
    """

    counts: tuple[int, int, int] | None
    changes: tuple[Mapping[str, Any], ...] = ()
    complete: bool = False
    matches_configuration: bool = False
    outputs_only: bool = False

    def _actions(self, action: str) -> list[Mapping[str, Any]]:
        return [change for change in self.changes if change.get("action") == action]

    @property
    def removals(self) -> list[Mapping[str, Any]]:
        return [*self._actions("delete"), *self._actions("replace")]

    @property
    def state_only(self) -> bool:
        """Say whether the plan only moves, imports or forgets."""
        listed = {change.get("action") for change in self.changes}
        return bool(listed) and listed <= {"import", "move", "forget"} and not any(self.counts or ())

    @property
    def known(self) -> bool:
        return self.counts is not None or self.outputs_only or self.state_only

    @property
    def destructive(self) -> bool:
        return bool(self.counts and self.counts[2]) or bool(self.removals)

    @property
    def unchanged(self) -> bool:
        return self.counts == (0, 0, 0) and not self.state_only

    def words(self) -> str:
        """Put removal first and keep replacement apart from deletion when the text proves both."""
        if not self.known:
            return "change totals unknown"
        if self.outputs_only:
            return "no resource changes, output values change"
        state = [f"{len(self._actions(action))} {text}" for action, text in _STATE_WORDS if self._actions(action)]
        add, change, destroy = self.counts or (0, 0, 0)
        if not (add or change or destroy):
            return ", ".join(["no resource changes", *state])
        if self.complete:
            replaced = len(self._actions("replace"))
            pairs = ((destroy - replaced, "to delete"), (replaced, "to replace"),
                     (add - replaced, "to create"), (change, "to update"))
        else:
            pairs = ((destroy, "to destroy, replacements included"), (add, "to add"), (change, "to change"))
        return ", ".join([*(f"{number} {text}" for number, text in pairs if number), *state])

    def native_totals(self) -> str:
        """Repeat the printed totals when the words above split them differently."""
        if not self.complete or self.counts is None or not self._actions("replace"):
            return ""
        add, change, destroy = self.counts
        return (
            f"The plan prints this as {add} to add, {change} to change, {destroy} to destroy. "
            "A replacement counts as one add and one destroy."
        )

    def removal_lines(self, limit: int = MAX_LISTED_RESOURCES) -> list[str]:
        """Name what goes away, up to ``limit`` of each kind. The order and the cause appear only when the plan prints them."""
        lines = []
        for action, title in (("delete", "To delete"), ("replace", "To replace")):
            found = self._actions(action)
            if not found:
                continue
            lines += ["", f"**{title}**", ""]
            lines += [_removal_line(change) for change in found[:limit]]
            if len(found) > limit:
                lines.append(f"- and {len(found) - limit} more in the plan")
        if lines and not self.complete:
            lines += ["", "This list is not complete. Check the full plan for more deletions and replacements."]
        return lines[1:]


def _removal_line(change: Mapping[str, Any]) -> str:
    details = []
    if order := _ORDER_TEXT.get(str(change.get("replace_order"))):
        details.append(order)
    fields = change.get("fields")
    forced = [item["path"] for item in fields if item.get("forces_replacement") and item.get("path")] if isinstance(fields, list) else []
    if forced:
        details.append(f"forced by {', '.join(inline_code(path) for path in forced[:3])}")
    if change.get("reason"):
        # The plan starts most of its reasons with this word itself.
        before, because, cause = str(change["reason"]).partition("because ")
        details.append(f"because {inline_code(cause)}" if because and not before else inline_code(change["reason"]))
    return f"- {inline_code(change['address'])}" + (f": {', '.join(details)}" if details else "")


# The facts of the folders in one request, by the digest of their plan text. A run shows each plan in
# its own comment and again in the list of all folders. No plan text and no value is kept here.
_RECENT_FACTS: OrderedDict[bytes, PlanFacts] = OrderedDict()
# Masked plan text for the same digest as ``_RECENT_FACTS``. Redacted text only; evicted in lockstep.
_RECENT_MASKED: OrderedDict[bytes, str] = OrderedDict()
_ONLY_ACTION = {action: {"action": action} for action in ("create", "update", "read", "move", "import", "forget")}


def plan_facts(text: str) -> PlanFacts:
    """Read one complete plan text. A rejected or unreadable artifact proves nothing."""
    return _RECENT_FACTS.get(_digest(text)) or read_plan(text)[0]


def read_plan(text: str) -> tuple[PlanFacts, str | None]:
    """Return the facts and the text that ``redact_plan_text`` made, for a caller that also shows it.

    The text is None when the artifact proves nothing. Masking reads every line with many rules,
    so it is the slow part of a large plan and happens once here.
    """
    clean = _strip_ansi(text)
    if not clean.strip() or clean.startswith(_REJECTED):
        return PlanFacts(None), None
    key = _digest(text)
    if key in _RECENT_FACTS and key in _RECENT_MASKED:
        _RECENT_FACTS.move_to_end(key)
        _RECENT_MASKED.move_to_end(key)
        return _RECENT_FACTS[key], _RECENT_MASKED[key]
    masked = redact_plan_text(clean)
    facts = _facts(clean, masked)
    _RECENT_FACTS[key] = facts
    _RECENT_MASKED[key] = masked
    _RECENT_FACTS.move_to_end(key)
    _RECENT_MASKED.move_to_end(key)
    if len(_RECENT_FACTS) > MAX_FOLDERS_PER_REQUEST:
        _RECENT_FACTS.popitem(last=False)
        _RECENT_MASKED.popitem(last=False)
    return facts, masked


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


def _shown_change(change: Mapping[str, Any]) -> Mapping[str, Any]:
    """Keep what a removal line shows, without the values."""
    if change["action"] not in DESTRUCTIVE_ACTIONS:
        return _ONLY_ACTION[change["action"]]
    forced = [
        {"path": item["path"], "forces_replacement": True}
        for item in change["fields"] if item.get("forces_replacement") and item.get("path")
    ]
    return {**change, "fields": forced}


def outline_facts(text: str) -> PlanFacts:
    """Read the totals and the resource headings of one plan, and skip every resource body.

    It masks nothing but the names it returns, so many large plans are quick to read. It names the first
    ``MAX_LISTED_RESOURCES`` deletions and the first as many replacements. Later ones have an empty address.
    """
    clean = _strip_ansi(text)
    if not clean.strip() or clean.startswith(_REJECTED):
        return PlanFacts(None)
    planned = planned_lines(clean.splitlines())
    changes: list[Mapping[str, Any]] = []
    named = dict.fromkeys(DESTRUCTIVE_ACTIONS, 0)
    recognized = planned is not None
    for action, address in filter(None, map(read_heading, planned or [])):
        recognized = recognized and bool(action)
        if action in DESTRUCTIVE_ACTIONS:
            named[action] += 1
            shown = public_address(address) if named[action] <= MAX_LISTED_RESOURCES else ""
            changes.append({"action": action, "address": shown})
        elif action:
            changes.append(_ONLY_ACTION[action])
    return _plan_facts(clean, tuple(changes), listed_all=recognized)


def _facts(clean: str, masked: str) -> PlanFacts:
    details = read_masked_details(masked)
    changes = tuple(_shown_change(change) for change in details.changes or ())
    return _plan_facts(clean, changes, listed_all=details.changes is not None and not details.omitted)


def _plan_facts(clean: str, changes: tuple[Mapping[str, Any], ...], *, listed_all: bool) -> PlanFacts:
    counts = read_plan_totals(clean).counts
    actions = [change["action"] for change in changes]
    replaced = actions.count("replace")
    listed = (actions.count("create") + replaced, actions.count("update"), actions.count("delete") + replaced)
    return PlanFacts(
        counts=counts,
        changes=changes,
        complete=listed_all and listed == (counts or (0, 0, 0)),
        matches_configuration=counts == (0, 0, 0) and re.search(r"^No changes\.", clean, re.MULTILINE) is not None,
        outputs_only=counts is None and _OUTPUTS_ONLY.search(clean) is not None,
    )


def actors_line(webhook: Mapping[str, Any]) -> str:
    """Name the recorded logins without ``@``, which would notify them again."""

    def login(key: str) -> str | None:
        value = webhook.get(key)
        return value if isinstance(value, str) and GITHUB_LOGIN.fullmatch(value) else None

    requested, confirmed = login("requested_by"), login("confirmed_by")
    parts = []
    if requested:
        opened = webhook.get("request_source") == "pull_request"
        parts.append(f"Started by a pull request event from {requested}." if opened else f"Requested by {requested}.")
    if confirmed:
        parts.append(f"Confirmed by {confirmed}.")
    return " ".join(parts)


def _done_words(counts: Mapping[str, Any], names: Iterable[tuple[str, str]]) -> str:
    return ", ".join(f"{int(counts.get(key) or 0)} {word}" for key, word in names)


_TOTALS = (("add", "added"), ("change", "changed"), ("destroy", "destroyed"))
_COMPLETED = (("create", "created"), ("update", "updated"), ("delete", "deleted"))


def applied_words(result: object) -> str:
    """Return the totals the finished command printed, or an empty string."""
    totals = result.get("totals") if isinstance(result, Mapping) else None
    return _done_words(totals, _TOTALS) if isinstance(totals, Mapping) else ""


def completed_words(result: object) -> str:
    """Return the operations that printed their completion, or an empty string when none did."""
    completed = result.get("completed") if isinstance(result, Mapping) else None
    if not isinstance(completed, Mapping) or not any(completed.get(key) for key, _ in _COMPLETED):
        return ""
    return _done_words(completed, _COMPLETED)


def unfinished_lines(result: object) -> list[str]:
    """List resources that failed or never reported a result. Either may have changed."""
    operations = result.get("operations") if isinstance(result, Mapping) else None
    if not isinstance(operations, list):
        return []
    words = {"failed": "failed, and may be partly done", "uncertain": "started, with no result recorded"}
    found = [item for item in operations if isinstance(item, Mapping) and item.get("status") in words]
    lines = [
        f"- {inline_code(item.get('address'))}: {inline_code(item.get('action')).strip('`')} {words[item['status']]}"
        for item in found[:MAX_LISTED_RESOURCES]
    ]
    if len(found) > MAX_LISTED_RESOURCES:
        lines.append(f"- and {len(found) - MAX_LISTED_RESOURCES} more")
    if result.get("operations_truncated"):  # type: ignore[union-attr]
        lines.append("- The recorded list is not complete. Check the command output.")
    return lines


def _error_lines(title: str, error: Mapping[str, Any]) -> list[str]:
    lines = [f"{title} {inline_code(error['summary'])}"]
    if error.get("file"):
        line = f" line {error['line']}" if type(error.get("line")) is int else ""
        lines.append(f"**Where:** {inline_code(error['file'])}{line}")
    if error.get("address"):
        lines.append(f"**Resource:** {inline_code(error['address'])}")
    if error.get("detail"):
        lines.append(f"**Detail:** {inline_code(error['detail'])}")
    return lines


def cause_text(details: object, *, limit: int = MAX_TERMINAL_EVIDENCE_ITEMS) -> str:
    """Show up to ``limit`` recorded errors, each with its place, and say how many are left out.

    The record is redacted already. Source lines are never in it.
    """
    if not isinstance(details, Mapping) or not details.get("summary"):
        return ""
    stored = details.get("errors")
    errors = [item for item in stored if isinstance(item, Mapping) and item.get("summary")] if isinstance(stored, list) else []
    # A row of an older release has only one error, but it counted them all.
    shown = (errors or [details])[:limit]
    count = details.get("error_count")
    total = max(count, len(errors)) if type(count) is int else len(shown)
    stage = inline_code(details.get("stage")).strip("`")
    if total == 1:
        return "  \n".join(_error_lines(f"**Error during {stage}:**", shown[0]))
    parts = [f"**{total} errors during {stage}:**"]
    parts += ["  \n".join(_error_lines(f"**Error {number}:**", error)) for number, error in enumerate(shown, start=1)]
    if more := total - len(shown):
        parts.append(f"{more} more error{' is' if more == 1 else 's are'} not shown here. The run files have the full output.")
    return "\n\n".join(parts)
