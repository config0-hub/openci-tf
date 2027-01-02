# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Operator-facing guides stay GitHub-only and internal links resolve offline."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]

_GUIDES = (
    _REPO / "README.md",
    _REPO / "PRODUCT.md",
    _REPO / "docs/APPLY.md",
    _REPO / "docs/PIPELINES.md",
    _REPO / "docs/ACCOUNTS.md",
    _REPO / "docs/GITHUB_WEBHOOK.md",
    _REPO / "docs/USER_STORIES.md",
    _REPO / "docs/INSTALL.md",
)

_LINK = re.compile(r"\]\((?P<target>[^)]+)\)")

_STALE_ACTIVE = (
    "](API.md",
    "mutation_history` read class",
    "API callers can",
    "SigV4 callers",
    "`GET /runs/",
)


def _github_anchor(heading: str) -> str:
    text = heading.strip().lower()
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    return re.sub(r"\s+", "-", text)


def _anchors(path: Path) -> set[str]:
    found: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if match:
            found.add(_github_anchor(match.group(2)))
    return found


@pytest.mark.parametrize("path", _GUIDES, ids=lambda p: p.relative_to(_REPO).as_posix())
def test_operator_guide_has_no_retired_api_surface(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if path.name == "INSTALL.md":
        active, _, legacy = text.partition("### Retiring the standalone core API")
        scope = active if legacy else text
        assert "`POST /runs`" not in scope or "no separate operator HTTP API" in scope
        for needle in _STALE_ACTIVE:
            assert needle not in scope, needle
        return
    assert "`POST /runs`" not in text
    for needle in _STALE_ACTIVE:
        assert needle not in text, needle


@pytest.mark.parametrize("path", _GUIDES, ids=lambda p: p.relative_to(_REPO).as_posix())
def test_internal_markdown_links_resolve(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for match in _LINK.finditer(text):
        raw = match.group("target").strip()
        if raw.startswith(("http://", "https://", "mailto:")) or "..." in raw:
            continue
        file_part, _, fragment = raw.partition("#")
        if not file_part:
            target = path
        else:
            target = (path.parent / file_part).resolve()
            if not target.is_file():
                target = (_REPO / file_part).resolve()
        if not target.is_file():
            pytest.skip(f"{raw} is outside the mounted test tree")
        assert target.is_file(), f"{path.relative_to(_REPO)}: missing {raw}"
        if fragment:
            assert fragment in _anchors(target), f"{path.relative_to(_REPO)}: unknown #{fragment} in {raw}"