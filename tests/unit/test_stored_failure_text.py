# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stored text is redacted again when comments and title masking read it for display."""
from __future__ import annotations

import copy
import json

import pytest

from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.plan_summary import public_address
from src.domain.formatters.artifacts import folder_comment
from src.domain.formatters.unmerged_apply import mask_stored_title
from tests.unit.test_failure_text_redaction import _SECRETS, _VALUE, _check_hidden, _each_secret

_CANARY = "Synthetic" + "Only87645"
_TOKEN = "_".join(("github", "pat", "FAKE" + _CANARY, _CANARY * 2))


def _comment_for_row(row: dict) -> str:
    outcome = {
        "succeeded": False,
        "folder": row.get("folder", "infra/a"),
        "account_id": "123456789012",
        "status": row.get("status", "failed"),
        **row.get("outcome", {}),
    }
    if row.get("failure_details"):
        outcome["failure_details"] = row["failure_details"]
    return folder_comment("infra/a", outcome, {}, action="plan")


@_each_secret
def test_an_old_row_is_hidden_in_pull_request_comments(secret):
    cut = f"failed with {secret}"
    cut = cut[: cut.index(_VALUE[:4]) + 10] + "..."
    for text in (f"failed on main.tf line 3 with {secret}", cut):
        row = {
            "folder": "infra/a",
            "status": "failed",
            "step_index": 1,
            "notification_error": text,
            "outcome": {"succeeded": False, "error": text, "credential_expired": True},
            "failure_details": {
                "stage": "apply",
                "summary": text,
                "file": "main.tf",
                "line": 3,
                "error_count": 2,
            },
        }
        shown = {
            "notification_error": redact_and_bound_terminal_evidence(row["notification_error"]),
            "outcome": {
                key: redact_and_bound_terminal_evidence(value) if isinstance(value, str) else value
                for key, value in row["outcome"].items()
            },
            "failure_details": {
                key: redact_and_bound_terminal_evidence(value) if isinstance(value, (str, list, dict)) else value
                for key, value in row["failure_details"].items()
            },
        }
        _check_hidden(shown)
        comment = _comment_for_row(row)
        _check_hidden(comment)
        assert (shown["outcome"]["succeeded"], shown["outcome"]["credential_expired"]) == (False, True)
        assert (shown["failure_details"]["file"], shown["failure_details"]["line"]) == ("main.tf", 3)


def _old_row(title: str, addresses: list[str]) -> dict:
    return {
        "folder": "infra/a",
        "status": "succeeded",
        "step_index": 1,
        "plan_counts": {"add": 7, "change": 0, "destroy": 2},
        "resource_changes": [{"address": address, "action": "create"} for address in addresses],
        "resource_changes_truncated": True,
        "unmerged_apply": {
            "pr_number": 12,
            "applied_at": 1,
            "pr_state": "open",
            "checked_at": 2,
            "title": title,
            "author": "sample-author",
        },
    }


@pytest.mark.parametrize("secret", [_TOKEN, f"DB_PASS={_CANARY}", f"API_TOKEN={_CANARY}"], ids=["token", "pass", "named-token"])
def test_an_old_pull_request_title_is_masked_when_read_for_display(secret):
    row = _old_row(f"Rotate {secret} now", ["a_b.c"])
    before = copy.deepcopy(row)
    title = mask_stored_title(row["unmerged_apply"]["title"])
    assert row == before
    assert _CANARY not in title
    assert title.startswith("Rotate ") and "***" in title and title.endswith(" now")


@pytest.mark.parametrize("name", [_TOKEN, f"DB_PASS={_CANARY}", f'DB_PASS="{_CANARY} x{_CANARY}"'], ids=["token", "named", "quoted"])
def test_an_old_title_shows_no_start_of_a_secret_at_its_cut(name):
    prefix = name[: name.index(_CANARY)]
    for shown_chars in range(1, len(name)):
        title = ("t" * (119 - shown_chars) + " " + name)[:120] + "\u2026"
        text = mask_stored_title(title)
        assert text.startswith("t" * (119 - shown_chars)) and text.endswith("\u2026")
        if shown_chars > len(prefix):
            assert _CANARY[0] not in text.replace("DB_PASS", "") and "FAKE" not in text, shown_chars


@pytest.mark.parametrize(
    "address",
    [
        f'aws_x.y["{_TOKEN}"]',
        f'module.a["{_TOKEN}"].aws_x.y["plain"]',
        f'module.a["plain"].aws_x.y["DB_PASS={_CANARY}"]',
        f'aws_x.y["{_TOKEN[:22]}...',
    ],
    ids=["resource-key", "module-key", "named", "cut"],
)
def test_an_old_address_loses_its_secret_key_and_keeps_its_row(address):
    plain = [
        "aws_sqs_queue.jobs[0]",
        'module.net["eu-west-1"].aws_subnet.a["public/1"]',
        'random_password.db["main"]',
        "aws_secretsmanager_secret.api_token",
        'a_b.c["***"]',
    ]
    row = _old_row("Add job queue", [plain[0], address, *plain[1:]])
    found = [public_address(change["address"]) for change in row["resource_changes"]]
    assert found[:1] + found[2:] == plain
    assert found[1].startswith(address.split("[")[0]) and "***" in found[1]
    assert _CANARY[:4] not in found[1] and "FAKE" not in found[1]
    assert row["plan_counts"] == {"add": 7, "change": 0, "destroy": 2}


@pytest.mark.parametrize(
    "title",
    [
        "Add job queue | 50% faster",
        "\u65b0\u3057\u3044" * 40 + "\u2026",
        "Work in progress\u2026",
        "***",
        "Set DB_PASS=*** now",
    ],
)
def test_a_safe_stored_title_is_unchanged(title):
    row = _old_row(title, [])
    assert mask_stored_title(row["unmerged_apply"]["title"]) == title