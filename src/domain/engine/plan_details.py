# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Make plan text safe to show, and read its before and after values.

Terraform and OpenTofu print the same layout. The closing line of a block, list,
map or heredoc starts in the column where the name of its attribute starts, and
everything inside is indented further. Both functions follow that layout only.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from itertools import groupby

from src.core.terminal_evidence import (
    names_a_secret,
    redact_each_side,
    redact_named_secrets,
    redact_neighbor_secrets,
    redact_secret_shapes,
    redact_text,
)
from src.domain.engine.artifact_limits import MAX_PLAN_CHANGES_BYTES, MAX_PLAN_FIELDS_PER_CHANGE
from src.domain.engine.plan_summary import DESTRUCTIVE_ACTIONS, planned_lines, public_address, read_heading

_LINE = re.compile(r"(?P<lead> *(?:(?:-/\+|\+/-|<=|[-+~]) +)?)(?P<rest>.*)", re.DOTALL)
_ATTRIBUTE = re.compile(r'(?P<name>"(?:[^"\\]|\\.)*"|[^\s"=#{}()\[\]]+)(?P<equals>\s+=\s)(?P<value>.*)')
_BLOCK = re.compile(r'([\w-]+)(?: "[^"]*")* \{')
_NOTES = ("forces replacement", "whitespace changes")
# A quote without its end takes the rest, so the text after it is not read again from every later quote.
_QUOTED_OR_ARROW = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\\?\Z)| -> ')
_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d[\w.+-]*|true|false|null|\([^()]*\)')
_REASON = re.compile(r" {1,2}# \((.*)\)")
_HEREDOC = re.compile(r"<<[-~]?EOT$")
_OPENERS = ("{", "[", "(")
_CLOSERS = ("}", "]", ")")
_UNKNOWN = "(known after apply)"
_HIDDEN = '"***"'
_HIDDEN_BY_TOOL = ("(sensitive value)", "(write-only attribute)")
_SENSITIVE_BLOCK = "# At least one attribute in this block is (or was) sensitive"
# Says nothing about the secret itself.
_HARMLESS = re.compile(r'true|false|null|""|\((?:known after apply|sensitive value|write-only attribute)\)')
_MAX_VALUE_CHARS = 500


def _split_line(line: str) -> tuple[str, int, str]:
    """Return the change symbol, the column of the text and the text."""
    match = _LINE.fullmatch(line)
    assert match is not None  # the pattern accepts every line
    return match["lead"].strip(), len(match["lead"]), match["rest"]


def _split_note(text: str) -> tuple[str, str]:
    for note in _NOTES:
        before = text.removesuffix(f"# {note}")
        if before != text and before[-1:].isspace():
            return before.rstrip(), note
    return text, ""


def _sides(value: str) -> list[str]:
    """Split at the arrows that are not inside a quoted string."""
    sides, start = [], 0
    for match in _QUOTED_OR_ARROW.finditer(value):
        if match[0] == " -> ":
            sides.append(value[start:match.start()])
            start = match.end()
    return [*sides, value[start:]]


def _opens(value: str) -> bool:
    return value.endswith(_OPENERS) or bool(_HEREDOC.search(value))


def _closes(column: int, rest: str, opened_at: int) -> bool:
    return column <= opened_at and rest.startswith((*_CLOSERS, "EOT"))


def redact_plan_text(text: str) -> str:
    """Hide the secrets that plan or apply output shows in the clear.

    An attribute with a secret looking name loses all its values, old and new.
    Other lines lose the secrets the shared redactor knows and name=value pairs.
    """
    return redact_each_side(text, _redact_plan)


def _redact_plan(text: str) -> str:
    # These come first. Hiding part of a line can break the format they are known by.
    text = redact_neighbor_secrets(redact_secret_shapes(text))
    # Finished lines stay apart, because the shared redactor would cut "(known after apply)".
    lines: list[tuple[bool, str]] = []
    hidden_at: int | None = None
    heredoc_at: int | None = None
    named_secret_at: int | None = None
    for line in text.split("\n"):
        symbol, column, rest = _split_line(line)
        if hidden_at is not None:
            if _closes(column, rest, hidden_at) and not _opens(rest):
                hidden_at = None
            continue
        if heredoc_at is not None:
            if _closes(column, rest, heredoc_at) and not _HEREDOC.search(rest):
                heredoc_at = None
            lines.append((False, redact_named_secrets(line)))
            continue
        if named_secret_at is not None and column < named_secret_at and rest.startswith(_CLOSERS):
            named_secret_at = None
        attribute = _ATTRIBUTE.fullmatch(rest)
        if attribute is None:
            if _HEREDOC.search(rest):
                heredoc_at = column
            lines.append((False, redact_named_secrets(line)))
            continue
        name = attribute["name"].strip('"')
        value, note = _split_note(attribute["value"])
        if name.lower() in {"name", "key"}:
            # A list of variables prints the name and the value as two attributes.
            named = any(names_a_secret(side.strip('",')) for side in _sides(value))
            named_secret_at = column if named else None
        if not names_a_secret(name) and not (name.lower() == "value" and named_secret_at == column):
            if _HEREDOC.search(value):
                heredoc_at = column
            lines.append((False, redact_named_secrets(line)))
            continue
        if _opens(value):
            hidden_at = column
            value = f"{_HIDDEN} -> {_HIDDEN}" if symbol == "~" else _HIDDEN
        else:
            comma = "," if value.endswith(",") else ""
            value = " -> ".join(
                side if _HARMLESS.fullmatch(side) else _HIDDEN for side in _sides(value.removesuffix(","))
            ) + comma
        start = line[:column] + attribute["name"] + attribute["equals"]
        lines.append((True, start + value + (f" # {note}" if note else "")))
    parts = []
    for finished, group in groupby(lines, key=lambda item: item[0]):
        part = "\n".join(line for _, line in group)
        parts.append(part if finished else redact_text(part))
    return "\n".join(parts)


@dataclass(frozen=True)
class PlanDetails:
    """``changes`` is None when the text does not show one complete plan. That is never "no changes"."""

    changes: list[dict[str, object]] | None = None
    omitted: int = 0


@dataclass
class _Container:
    column: int
    path: str
    is_list: bool
    symbol: str
    forces: bool
    fields_before: int


@dataclass
class _Body:
    """The changed attributes of one resource, filled line by line."""

    fields: list[dict[str, object]] = field(default_factory=list)
    unreadable: int = 0
    open: list[_Container] = field(default_factory=list)
    heredoc: _Container | None = None

    def add(self, path: str, symbol: str, forces: bool, **values: object) -> None:
        change = {"+": "add", "-": "remove"}.get(symbol, "update")
        entry: dict[str, object] = {"path": path, "change": change, **values}
        if forces:
            entry["forces_replacement"] = True
        self.fields.append(entry)

    def read(self, line: str) -> bool:
        """Read one line. Returns False on the line that closes the resource."""
        symbol, column, rest = _split_line(line)
        if self.heredoc is not None:
            if _closes(column, rest, self.heredoc.column) and not _HEREDOC.search(rest):
                self._close_value(self.heredoc, rest.removeprefix("EOT"))
                self.heredoc = None
            return True
        if rest.startswith(_SENSITIVE_BLOCK):
            self.add(self.open[-1].path, self.open[-1].symbol, self.open[-1].forces, sensitive=True)
        if not rest or rest.startswith("#"):
            return True
        if rest.startswith(_CLOSERS):
            closed = self.open.pop()
            self._close_container(closed, rest[1:])
            return bool(self.open)
        rest, note = _split_note(rest)
        parent = self.open[-1]
        forces = parent.forces or note == "forces replacement"
        if attribute := _ATTRIBUTE.fullmatch(rest):
            name = attribute["name"].strip('"')
            step = f".{name}" if re.fullmatch(r"[\w-]+", name) else f'["{name}"]'
            path, value = (parent.path + step).removeprefix("."), attribute["value"]
        elif block := _BLOCK.fullmatch(rest):
            path, value = f"{parent.path}.{block[1]}".removeprefix("."), "{"
        else:
            path, value = parent.path + ("[]" if parent.is_list else ""), rest
        opened = _Container(column, path, value.endswith("["), symbol, forces, len(self.fields))
        if _HEREDOC.search(value):
            self.heredoc = opened
        elif value.endswith(_OPENERS):
            self.open.append(opened)
        elif symbol:
            self._scalar(path, symbol, forces, value.removesuffix(","))
        return True

    def _scalar(self, path: str, symbol: str, forces: bool, value: str) -> None:
        sides = _sides(value)
        hidden = any(side in _HIDDEN_BY_TOOL or side == _HIDDEN for side in sides)
        readable = len(sides) == 2 or (len(sides) == 1 and (symbol in {"+", "-"} or hidden))
        if not readable or not all(_LITERAL.fullmatch(side) for side in sides):
            self.unreadable += 1
            return
        values: dict[str, object] = {}
        if hidden:
            values["sensitive"] = True
        elif any(len(side) > _MAX_VALUE_CHARS for side in sides):
            values["multiline"] = True
        else:
            if symbol != "+":
                values["before"] = sides[0]
            if symbol != "-" and sides[-1] != _UNKNOWN:
                values["after"] = sides[-1]
        if symbol != "-" and sides[-1] == _UNKNOWN:
            values["unknown_after_apply"] = True
        self.add(path, symbol, forces, **values)

    def _close_value(self, value: _Container, tail: str) -> None:
        if value.symbol:
            unknown = {"unknown_after_apply": True} if _UNKNOWN in tail else {}
            self.add(value.path, value.symbol, value.forces, multiline=True, **unknown)

    def _close_container(self, closed: _Container, tail: str) -> None:
        tail = _split_note(tail)[0].strip(" ,")
        if tail not in {"", "-> null"}:
            # The printed members are only the old value. They are not being removed.
            del self.fields[closed.fields_before:]
            self._close_value(closed, tail)
        elif closed.forces and self.open and len(self.fields) == closed.fields_before:
            self.add(closed.path, closed.symbol, True, multiline=True)


def _read_body(lines: list[str], start: int) -> tuple[_Body, int]:
    """Read the resource that opens on line ``start``. Returns it and the next line."""
    body = _Body()
    symbol, column, _ = _split_line(lines[start])
    body.open.append(_Container(column, "", False, symbol, False, 0))
    for index in range(start + 1, len(lines)):
        if not body.read(lines[index]):
            return body, index + 1
    return body, len(lines)


def _change(action: str, address: str, reasons: list[str], symbol: str, body: _Body | None) -> dict[str, object]:
    change: dict[str, object] = {"address": public_address(address), "action": action}
    if order := {"-/+": "delete_then_create", "+/-": "create_then_delete"}.get(symbol):
        change["replace_order"] = order
    if reasons:
        change["reason"] = "; ".join(reasons)[:_MAX_VALUE_CHARS]
    fields = body.fields if body else []
    omitted = (body.unreadable if body else 1) + max(0, len(fields) - MAX_PLAN_FIELDS_PER_CHANGE)
    change["fields"] = fields[:MAX_PLAN_FIELDS_PER_CHANGE]
    if omitted:
        change["fields_omitted"] = omitted
    return change


def _bounded(changes: list[dict[str, object]]) -> list[dict[str, object]]:
    """Keep what fits, in plan order.

    Every deletion and replacement gets its place before any field does, because a
    deleted resource prints all its attributes and a few can fill the whole budget.
    """
    order = sorted(range(len(changes)), key=lambda item: changes[item]["action"] not in DESTRUCTIVE_ACTIONS)
    kept: dict[int, dict[str, object]] = {}
    size = 0

    def keep(index: int, change: dict[str, object]) -> None:
        nonlocal size
        added = len(json.dumps(change)) - (len(json.dumps(kept[index])) if index in kept else 0)
        if size + added <= MAX_PLAN_CHANGES_BYTES:
            size += added
            kept[index] = change

    for index in order:
        if changes[index]["action"] in DESTRUCTIVE_ACTIONS:
            keep(index, _without_fields(changes[index]))
    for index in order:
        keep(index, changes[index])
    return [kept[index] for index in sorted(kept)]


def _without_fields(change: dict[str, object]) -> dict[str, object]:
    fields = change["fields"]
    assert isinstance(fields, list)
    if not fields:
        return change
    omitted = change.get("fields_omitted", 0)
    assert isinstance(omitted, int)
    return {**change, "fields": [], "fields_omitted": omitted + len(fields)}


def parse_plan_details(text: str) -> PlanDetails:
    """Read each planned change from complete plan text. The result holds no hidden value."""
    return read_masked_details(redact_plan_text(text))


def read_masked_details(masked: str) -> PlanDetails:
    """Do the same for text that ``redact_plan_text`` returned, so a caller that shows it masks once."""
    lines = planned_lines(masked.split("\n"))
    if lines is None:
        return PlanDetails()
    changes: list[dict[str, object]] = []
    unrecognized = index = 0
    while index < len(lines):
        heading = read_heading(lines[index])
        index += 1
        if heading is None:
            continue
        action, address = heading
        reasons = []
        while index < len(lines) and (reason := _REASON.fullmatch(lines[index])):
            reasons.append(reason[1])
            index += 1
        symbol, body = "", None
        if index < len(lines) and lines[index].endswith("{"):
            symbol = _split_line(lines[index])[0]
            body, index = _read_body(lines, index)
        if not action:
            unrecognized += 1
            continue
        changes.append(_change(action, address, reasons, symbol, body))
    kept = _bounded(changes)
    return PlanDetails(kept, unrecognized + len(changes) - len(kept))
