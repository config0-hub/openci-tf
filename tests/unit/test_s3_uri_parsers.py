# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The three S3 URI parsers of today, and the inputs on which they differ."""
from __future__ import annotations

from typing import Any

import pytest

from src.services.api.artifact_access import _s3_parts
from src.services.render.artifact_access import _s3_bucket_key
from src.services.run_folder import collect

_REFUSED = "ValueError"


def _render_parser(uri: str, _monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    return _s3_bucket_key(uri)


def _api_parser(uri: str, _monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    return _s3_parts(uri)


def _collect_parser(uri: str, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """Collect parses inline, so read the answer off the S3 call that follows."""
    reads: list[tuple[str, str]] = []

    def get_bounded_json(bucket: str, key: str, *_args: Any, **_kwargs: Any) -> None:
        reads.append((bucket, key))

    monkeypatch.setattr(collect, "get_bounded_json", get_bounded_json)
    collect._step_failure_evidence(uri)
    assert len(reads) == 1
    return reads[0]


def _answer(parser: Any, uri: str, monkeypatch: pytest.MonkeyPatch) -> object:
    try:
        return parser(uri, monkeypatch)
    except ValueError:
        return _REFUSED


# uri, render, api, collect
_ROWS = [
    pytest.param(
        "s3://bucket/a/b.json",
        ("bucket", "a/b.json"),
        ("bucket", "a/b.json"),
        ("bucket", "a/b.json"),
        id="plain",
    ),
    pytest.param(
        "s3://bucket//a",
        ("bucket", "a"),
        ("bucket", "/a"),
        ("bucket", "/a"),
        id="leading-slash-in-key",
    ),
    pytest.param(
        "s3://bucket/a?b",
        ("bucket", "a"),
        ("bucket", "a?b"),
        ("bucket", "a?b"),
        id="question-mark-in-key",
    ),
    pytest.param(
        "s3://bucket/a#b",
        ("bucket", "a"),
        ("bucket", "a#b"),
        ("bucket", "a#b"),
        id="hash-in-key",
    ),
    pytest.param(
        "s3://bucket/a\tb",
        ("bucket", "ab"),
        ("bucket", "a\tb"),
        ("bucket", "a\tb"),
        id="tab-in-key",
    ),
    pytest.param(
        " s3://bucket/a",
        ("bucket", "a"),
        _REFUSED,
        (" s3:", "/bucket/a"),
        id="leading-space",
    ),
    pytest.param(
        "S3://bucket/a",
        ("bucket", "a"),
        _REFUSED,
        ("S3:", "/bucket/a"),
        id="upper-case-scheme",
    ),
    pytest.param(
        "https://bucket/a",
        _REFUSED,
        _REFUSED,
        ("https:", "/bucket/a"),
        id="other-scheme",
    ),
    pytest.param(
        "bucket/a",
        _REFUSED,
        _REFUSED,
        ("bucket", "a"),
        id="no-scheme",
    ),
    pytest.param(
        "s3://bucket/",
        _REFUSED,
        _REFUSED,
        ("bucket", ""),
        id="empty-key",
    ),
    pytest.param(
        "s3:///a",
        _REFUSED,
        _REFUSED,
        ("", "a"),
        id="empty-bucket",
    ),
    pytest.param(
        "s3://bucket",
        _REFUSED,
        _REFUSED,
        _REFUSED,
        id="no-slash-after-bucket",
    ),
]


@pytest.mark.parametrize(("uri", "render", "api", "collected"), _ROWS)
def test_parsers_differ_on_these_inputs(
    monkeypatch: pytest.MonkeyPatch,
    uri: str,
    render: object,
    api: object,
    collected: object,
) -> None:
    assert _answer(_render_parser, uri, monkeypatch) == render
    assert _answer(_api_parser, uri, monkeypatch) == api
    assert _answer(_collect_parser, uri, monkeypatch) == collected
