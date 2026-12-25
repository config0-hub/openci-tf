# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Structured log line tests."""

from __future__ import annotations

import json
import logging
import sys

from src.core.logging import _JsonFormatter

_KEPT_FIELDS = {
    "trace_id": "trace-1",
    "run_id": "run-1",
    "order_name": "order-1",
    "action": "plan",
    "repo": "example/infra",
    "source": "webhook",
    "trigger_id": "trigger-1",
    "event_type": "issue_comment",
    "status_code": 200,
    "folder": "network",
    "exec_id": "run-1.0a1b2c3d.1",
    "attempt": 1,
    "route": "GET /runs",
}


def _log_entry(*, extra=None, exc_info=None) -> dict:
    record = logging.getLogger("tests.logging").makeRecord(
        "tests.logging", logging.INFO, __file__, 1, "folder %s", ("network",), exc_info, extra=extra
    )
    return json.loads(_JsonFormatter().format(record))


def test_json_formatter_keys_are_pinned():
    plain = _log_entry()
    assert plain.pop("timestamp")
    assert plain == {"level": "INFO", "logger": "tests.logging", "message": "folder network"}

    try:
        raise ValueError("boom")
    except ValueError:
        full = _log_entry(extra={**_KEPT_FIELDS, "error": "not logged"}, exc_info=sys.exc_info())
    assert full.pop("timestamp")
    assert full.pop("exception").endswith("ValueError: boom")
    assert full == {**plain, **_KEPT_FIELDS}
