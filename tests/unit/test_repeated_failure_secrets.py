# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Named secrets must not reappear on later lines without their label."""

from __future__ import annotations

import json

import pytest

from src.core.terminal_evidence import (
    redact_and_bound_terminal_evidence,
    redact_output_text,
    redact_text,
    sanitize_captured_output,
)
from src.domain.engine.failure_details import parse_failure_details
from src.domain.formatters.artifacts import folder_comment

_CANARY = "SYNTHFAKESECRET9"
_SHORT = "Synt7A!"
_OTHER = "SECONDSECRET99"
_ACCOUNT = "123456789012"


def test_yaml_block_markers_are_not_repeat_literals() -> None:
    text = "- note: |\n+ DB_PASS: |\n  739215\n  port: 8081"
    shown = sanitize_captured_output(text)
    assert "note: |" in shown
    assert "739215" not in shown


def test_short_labelled_password_from_review_probe_is_scrubbed_on_error_echo() -> None:
    text = f"password={_SHORT}\nError: rejected {_SHORT}"
    for redactor in (sanitize_captured_output, redact_output_text):
        shown = redactor(text)
        assert _SHORT not in shown
        assert "***" in shown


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


_PROBE_SECRET = "Qz7kW9pL3mTnV5xR"


@pytest.mark.parametrize(
    "text",
    [
        f"postgres://u:{_PROBE_SECRET}@h/db\nretry with {_PROBE_SECRET}",
        f"Authorization: Bearer {_PROBE_SECRET}\nfailed token {_PROBE_SECRET}",
        f'export TOKEN={_PROBE_SECRET}\n+ echo {_PROBE_SECRET}',
    ],
    ids=["url_password_repeat", "bearer_repeat", "upperenv_repeat"],
)
def test_repeat_redaction_scrubs_values_redacted_early_by_split_secrets(text: str) -> None:
    for redactor in (sanitize_captured_output, redact_output_text):
        shown = redactor(text)
        assert _PROBE_SECRET not in shown
        assert "***" in shown
    bounded = str(redact_and_bound_terminal_evidence(text))
    assert _PROBE_SECRET not in bounded


@pytest.mark.parametrize(
    "text",
    [
        "PWD=/work OLDPWD=/home",
        "Server=db;Database=x PWD=/work ls",
        "status PASS",
        "bypass=true compass=north",
    ],
    ids=["pwd_env", "pwd_in_connection_line", "pass_result", "bypass_word"],
)
def test_ordinary_text_survives_repeat_pass(text: str) -> None:
    assert redact_output_text(text) == text
    assert sanitize_captured_output(text) == text


def test_boolean_and_terraform_metadata_values_are_not_repeat_literals() -> None:
    rds = (
        "Error: creating RDS DB Instance: InvalidParameterCombination\n\n"
        "  on main.tf line 3:\n"
        "   3: manage_master_user_password = true\n"
        "   4: publicly_accessible = true\n"
        "   5: storage_encrypted = true\n"
    )
    shown = redact_output_text(rds)
    assert "manage_master_user_password = ***" in shown
    assert "publicly_accessible = true" in shown
    assert "storage_encrypted = true" in shown

    known = "Error: x\n  password = (known after apply)\n  arn = (known after apply)\n"
    assert "arn = (known after apply)" in redact_output_text(known)

    sensitive = "  password = (sensitive value)\n  x = (sensitive value)\n"
    assert "(sensitive value)" in redact_output_text(sensitive)

    scan = "    6      manage_master_user_password = true\n    9  [   publicly_accessible = true\n"
    assert "publicly_accessible = true" in redact_output_text(scan)


_HUNTER = "hunter"
_LONG_PW = "correcthorsebattery"


@pytest.mark.parametrize(
    "text",
    [
        f"Error: login failed\n  password = {_HUNTER}\n  server said: bad password {_HUNTER}.\n",
        f"Error: login failed\n  password = {_HUNTER}\n  tried db-{_HUNTER} and {_HUNTER}-db\n",
        f"Error: login\n  password = {_HUNTER}\n  user_{_HUNTER} rejected\n",
        f"Error: login\n  password = {_HUNTER}\n  redis {_HUNTER}.example\n",
        f"Error: login\n  password = {_LONG_PW}\n  auth failed for '{_LONG_PW}'.\n",
        f"Error: x\n  Authorization: Bearer abcdefghijk\n  token abcdefghijk.\n",
        f"Error: postgres://app:correcthorse@db:5432/x\nError: server rejected correcthorse.\n",
    ],
    ids=["period", "dash", "underscore", "host", "quoted", "bearer", "url"],
)
def test_recheck_lowercase_repeat_scrub_beside_punctuation(text: str) -> None:
    for redactor in (sanitize_captured_output, redact_output_text):
        shown = redactor(text)
        assert _HUNTER not in shown
        assert _LONG_PW not in shown
        assert "correcthorse" not in shown
        assert "abcdefghijk" not in shown
        assert "***" in shown


@pytest.mark.parametrize(
    "text,secret",
    [
        (
            "Error: login\n  password = (S3cretXY9\n  tried (S3cretXY9 twice\n",
            "S3cretXY9",
        ),
        (
            'Error: login\n  password = "var.S3cret"\n  tried var.S3cret\n',
            "var.S3cret",
        ),
        (
            "Error: login\\n  password = correcthorsebattery\\ncorrecthorsebattery\\nx\n",
            "correcthorsebattery",
        ),
        (
            "Error: x\n  token = correcthorsebattery\n  GET https://h/correcthorsebattery.json\n",
            "correcthorsebattery",
        ),
    ],
    ids=["paren", "quoted_var_literal", "escaped_newline", "url_path"],
)
def test_recheck_residual_leaks_are_scrubbed(text: str, secret: str) -> None:
    for redactor in (sanitize_captured_output, redact_output_text):
        shown = redactor(text)
        assert secret not in shown
        assert "***" in shown


def test_provider_diagnostic_phrases_from_recheck_survive_redaction() -> None:
    conflict = (
        '\nError: Conflicting configuration arguments\n\n"password": conflicts with password_wo\n'
        '\n"identifier": conflicts with identifier_prefix\n'
    )
    oneof = '"password": one of `password,password_wo` must be specified\n'
    must = (
        "Error: invalid password: must be at least 8 characters\n\n"
        "Error: bucket name must be lowercase\n"
    )
    for text in (conflict, oneof, must):
        shown = redact_output_text(text)
        assert "conflicts with" in shown or "one of" in shown or "must be" in shown
    assert "conflicts with password_wo" in redact_output_text(conflict)
    assert "one of" in redact_output_text(oneof)
    assert "must be at least" in redact_output_text(must)
    assert "must be lowercase" in redact_output_text(must)


def test_label_diagnostics_and_substrings_stay_visible() -> None:
    title = "Error: password: The value is bad\n The bucket is bad\n"
    assert "The bucket is bad" in redact_output_text(title)

    passinv = "Error: password: invalid\nError: invalid engine version\n"
    assert "invalid engine version" in redact_output_text(passinv)

    token_req = "Error: token: required\n A value is required for bucket\n"
    assert "value is required for bucket" in redact_output_text(token_req)

    admin = (
        "Error: login failed\n  password = admin\n"
        "  role arn:aws:iam::1:role/admin-role administrator failed in module.admin\n"
    )
    shown = redact_output_text(admin)
    assert "administrator" in shown
    assert "admin-role" in shown

    post = 'Error: password = postgres\n  engine = "postgres" aws_db_instance.postgres\n'
    assert "aws_db_instance.postgres" in redact_output_text(post)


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


def test_yaml_parse_error_masks_embedded_password_but_keeps_diagnostic() -> None:
    text = "Error: YAML parse error on app/values.yaml: password: swordfish is not valid\n"
    shown = redact_output_text(text)
    assert "swordfish" not in shown
    assert "is not valid" in shown


def test_repeat_scrubs_short_assigned_credential_in_url_path() -> None:
    text = "password = hunter\nError: GET https://h/hunter failed\n"
    shown = redact_output_text(text)
    assert "hunter" not in shown
    assert "https://h/***" in shown


def test_repeat_scrubs_short_assigned_credential_before_url_query() -> None:
    text = "password = hunter\nError: GET https://h/hunter?x=1 failed\n"
    shown = redact_output_text(text)
    assert "hunter" not in shown
    assert "https://h/***?x=1" in shown


@pytest.mark.parametrize(
    "secret",
    ["The-Quick-Brown7Fox", "The.swordfish", "The$wordfish9", "The/abc+DEF123=="],
)
@pytest.mark.parametrize("redact", [redact_output_text, redact_text])
def test_password_that_starts_with_the_is_masked(redact, secret) -> None:
    assert secret not in redact(f"password: {secret}\n")


def test_sentence_after_the_label_stays_readable() -> None:
    text = "token: The security token included in the request is invalid\n"
    assert redact_output_text(text) == text


def test_colon_label_invalid_literal_is_masked_without_repeat_scrub() -> None:
    yaml_line = "                  password: invalid\n"
    shown = redact_output_text(yaml_line)
    assert "password: ***" in shown
    assert "password: invalid" not in shown
    prose = "Error: password: invalid\nError: invalid engine version\n"
    shown = redact_output_text(prose)
    assert "invalid engine version" in shown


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