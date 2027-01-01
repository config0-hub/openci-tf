# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep a GitHub comment within its size limit without broken Markdown.

Formatters already budget their plan text. This is the last guard before a post.
"""

from __future__ import annotations

import re

_MAX_COMMENT_CHARS = 60_000
_TRUNCATION_NOTE = "\n\n> Comment truncated for GitHub size limits. See S3 artifacts for full output.\n"
_FENCE = re.compile(r"^((?:> )?)(`{3,})(.*)$")
_BLOCK_TAG = re.compile(r"<(/?)(details|pre)\b[^>]*>", re.IGNORECASE)


def _closes(line: str, prefix: str, fence: str) -> bool:
    match = _FENCE.match(line)
    return bool(match and match[1] == prefix and len(match[2]) >= len(fence) and not match[3].strip())


def _fenced_ranges(lines: list[str]) -> list[tuple[int, int]]:
    """Return the content range of every closed code fence."""
    ranges = []
    start = 0
    opened: tuple[str, str] | None = None
    for index, line in enumerate(lines):
        if opened is None:
            if match := _FENCE.match(line):
                opened, start = (match[1], match[2]), index + 1
        elif _closes(line, *opened):
            ranges.append((start, index))
            opened = None
    return ranges


def _shrink_largest_block(body: str, max_chars: int) -> str:
    """Drop whole lines from the end of the largest code block. The other sections stay."""
    lines = body.split("\n")

    def size(block: tuple[int, int]) -> int:
        return sum(len(line) + 1 for line in lines[block[0]:block[1]])

    blocks = _fenced_ranges(lines)
    excess = len(body) - max_chars
    # When the bulk is outside the code blocks, emptying them would cost evidence for nothing.
    if not blocks or sum(map(size, blocks)) < excess:
        return body
    start, end = max(blocks, key=size)
    while end > start and excess > 0:
        end -= 1
        excess -= len(lines.pop(end)) + 1
    return "\n".join(lines)


def _open_markdown_endings(text: str) -> str:
    """Return the lines that close a fence or an HTML block left open by a cut."""
    opened: tuple[str, str] | None = None
    tags: list[str] = []
    for line in text.split("\n"):
        if opened is not None:
            opened = None if _closes(line, *opened) else opened
        elif match := _FENCE.match(line):
            opened = (match[1], match[2])
        else:
            for closing, tag in _BLOCK_TAG.findall(line):
                if not closing:
                    tags.append(tag.lower())
                elif tags:
                    tags.pop()
    ending = f"\n{opened[0]}{opened[1]}" if opened else ""
    return ending + "".join(f"\n\n</{tag}>" for tag in reversed(tags))


def _cut_end(body: str, max_chars: int) -> str:
    """Keep the start of the body and close what the cut left open."""
    keep = max_chars
    while keep > 0:
        kept = body[:keep]
        # A very long single line is cut inside the line. Otherwise stop at a whole line.
        if "\n" in kept and len(kept) < len(body):
            whole = kept.rsplit("\n", 1)[0]
            kept = whole if len(whole) > keep // 2 else kept
        kept = kept.rstrip()
        closed = kept + _open_markdown_endings(kept)
        if len(closed) <= max_chars:
            return closed
        keep = len(kept) - (len(closed) - max_chars)
    return ""


def bound_comment(body: str, *, max_chars: int = _MAX_COMMENT_CHARS, suffix: str = "") -> str:
    """Return the body within ``max_chars``. The suffix holds the comment marker and always stays."""
    if len(body) + len(suffix) <= max_chars:
        return f"{body}{suffix}"
    room = max_chars - len(_TRUNCATION_NOTE) - len(suffix)
    if room <= 0:
        return suffix[-max_chars:]
    while len(body) > room:
        shorter = _shrink_largest_block(body, room)
        if len(shorter) == len(body):
            body = _cut_end(body, room)
            break
        body = shorter
    return f"{body.rstrip()}{_TRUNCATION_NOTE}{suffix}"
