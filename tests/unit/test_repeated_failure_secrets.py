# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Named secrets must not reappear on later lines without their label."""

from __future__ import annotations

import json

import pytest

from src.core.terminal_evidence import (
    redact_and_bound_terminal_evidence,
    redact_output_text,
    sanitize_captured_output,
)
from src.domain.engine.failure_details import parse_failure_details
from src.domain.formatters.artifacts import folder_comment

_CANARY = "SYNTHFAKESECRET9"
_OTHER = "SECONDSECRET99"
_ACCOUNT = "123456789012"


def test_labelled_value_is_hidden_when_error_repeats_it_without_a_label() -> None:
    text = f"password={_CANARY}\n\nError: Bad request {_CANARY}"
    for redactor in (sanitize_captured_output, redact_output_text):
        shown = redactor(text)
        assert _CANARY not in shown
        assert "***" in shown
    bounded = str(redact_and_bound_terminal_evidence(text))
    assert _CANARY not in bounded


def test_failure_details_and_comment_never_store_the_repeat() -> None:
    text = (
        f"export TF_VAR_db_password={_CANARY}\n\n"
        f"Error: Provider returned {_CANARY}\n"
        f"  on main.tf line 4:\n\nRefused.\n"
    )
    details = parse_failure_details(sanitize_captured_output(text))
    assert details is not None
    encoded = json.dumps(details)
    assert _CANARY not in encoded
    comment = folder_comment(
        "infra/a",
        {
            "account_id": _ACCOUNT,
            "status": "failed",
            "succeeded": False,
            "error": "step failed",
            "failure_details": {"stage": "plan", **details},
        },
        {},
    )
    assert _CANARY not in comment


@pytest.mark.parametrize(
    "text",
    [
        f'{{"password": "{_CANARY}"}}\nError: {_CANARY}',
        f"db_pass: {_CANARY}\nstderr: token expired ({_CANARY})",
        f"DB_PASS={_CANARY}\nrun failed with {_CANARY}",
        f'env: ["--password", "{_CANARY}"]\n{_CANARY} rejected',
        json.dumps({"name": "DB_PASS", "value": _CANARY}) + f"\nseen {_CANARY}",
    ],
    ids=["json", "yaml", "assign", "flag_list", "record"],
)
def test_repeat_redaction_covers_common_forms(text: str) -> None:
    shown = sanitize_captured_output(text)
    assert _CANARY not in shown


def test_ports_and_counts_beside_secrets_stay_visible() -> None:
    text = (
        "password=SHORT1\n"
        "opened port 8080 on 10.0.0.5\n"
        "plan: 3 to add, 0 to change\n"
        "Error: timeout on 8080\n"
    )
    shown = sanitize_captured_output(text)
    assert "8080" in shown
    assert "3 to add" in shown
    assert "SHORT1" not in shown


def test_several_named_values_are_all_scrubbed_from_later_lines() -> None:
    text = f"password={_CANARY}\ntoken={_OTHER}\n\nError: {_OTHER} then {_CANARY}"
    shown = sanitize_captured_output(text)
    assert _CANARY not in shown and _OTHER not in shown


def test_repeat_redaction_is_bounded_on_large_output() -> None:
    secret = "A" * 32
    text = f"password={secret}\n" + ("log line\n" * 5000) + f"Error: {secret}"
    shown = sanitize_captured_output(text)
    assert secret not in shown


def test_terraform_failure_shape_keeps_place_but_not_the_secret() -> None:
    text = (
        f"TF_VAR_api_key={_CANARY}\n\n"
        f"Error: authentication failed: {_CANARY}\n\n"
        f"  with provider[\"aws\"],\n"
        f"  on provider.tf line 12, in provider \"aws\":\n\n"
        "The API key is not valid.\n"
    )
    details = parse_failure_details(sanitize_captured_output(text))
    assert details is not None
    assert details.get("file") == "provider.tf"
    assert details.get("line") == 12
    assert _CANARY not in json.dumps(details)