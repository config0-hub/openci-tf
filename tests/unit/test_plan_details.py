# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plan details: what is read from real plan text and what is hidden for pull request display."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from src.domain.engine.artifact_limits import MAX_PLAN_CHANGES_BYTES, MAX_PLAN_FIELDS_PER_CHANGE
from src.domain.engine.failure_details import parse_failure_details
from src.domain.engine.plan_details import PlanDetails, parse_plan_details, redact_plan_text

_FIXTURES = Path(__file__).parents[1] / "fixtures/plan_text"
_TOOLS = ("terraform", "tofu")
_SAMPLES = ("sample-one", "sample-two", "env-one", "env-two", "json-one", "json-two", "script-one", "script-two",
            "nested-one", "nested-two", "escaped-one", "escaped-two", "c2FtcGxl", "sample-hidden-value")


def _text(name: str) -> str:
    return (_FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


def _plan(body: str, *, heading: str = "a_b.c must be replaced", symbol: str = "-/+") -> str:
    return (
        "Terraform will perform the following actions:\n\n"
        f'  # {heading}\n{symbol} resource "a_b" "c" {{\n{body}\n    }}\n\n'
        "Plan: 1 to add, 0 to change, 1 to destroy.\n"
    )


def _fields(body: str) -> list[dict[str, Any]]:
    [change] = parse_plan_details(_plan(body)).changes or []
    return change["fields"]  # type: ignore[return-value]


@pytest.mark.parametrize("tool", _TOOLS)
def test_real_replacements_deletes_and_reasons(tool):
    details = parse_plan_details(_text(f"{tool}-mixed"))
    assert details.omitted == 0
    changes = {str(change["address"]): change for change in details.changes or []}
    assert [change["action"] for change in changes.values()] == [
        "read", "replace", "update", "delete", "create", "update", "replace",
    ]
    assert changes["terraform_data.cbd"]["replace_order"] == "create_then_delete"
    assert changes["terraform_data.rep"]["replace_order"] == "delete_then_create"
    assert changes['terraform_data.each["b@x.com"]']["reason"] == 'because key ["b@x.com"] is not in for_each map'
    assert "reason" not in changes["terraform_data.rep"] and "replace_order" not in changes["terraform_data.keep"]
    assert changes["terraform_data.keep"]["fields"] == [
        {"path": "input", "change": "update", "before": '"one"', "after": '"two"'},
        {"path": "output", "change": "update", "before": '"one"', "unknown_after_apply": True},
    ]
    # The heredoc repeats plan headings and totals. None of them became a change.
    assert changes['terraform_data.each["a"]']["fields"] == [
        {"path": "input", "change": "update", "multiline": True},
        {"path": "output", "change": "update", "multiline": True, "unknown_after_apply": True},
    ]


@pytest.mark.parametrize("tool", _TOOLS)
def test_real_nested_values_and_secrets(tool):
    text = _text(f"{tool}-details")
    assert "sample-two" in text and "env-two" in text and "script-two" in text  # printed in the clear
    safe, details = redact_plan_text(text), parse_plan_details(text)
    for sample in _SAMPLES:
        assert sample not in safe
        assert sample not in json.dumps(details.changes)
    assert "PRIVATE KEY" not in safe and "echo two" in safe and '"mode-one" -> "mode-two"' in safe

    app, hidden, moved = details.changes or []
    fields = {field["path"]: field for field in app["fields"] if field["path"] != "input.env[].value"}  # type: ignore[attr-defined]
    for path in ("input.db_password", "input.policy.Statement[].api_token", "input.secrets"):
        assert fields[path] == {"path": path, "change": "update", "sensitive": True}
    assert fields["input.arrow"]["after"] == '"a -> two"'
    assert fields["input.gone"] == {"path": "input.gone", "change": "update", "before": '"old"', "after": "null"}
    assert fields["input.policy.Statement[].Action"]["before"] == '"s3:one"'
    # The old members of a value that is not known yet are not listed as removed.
    assert fields["output"] == {"path": "output", "change": "update", "multiline": True, "unknown_after_apply": True}
    assert not [path for path in fields if path.startswith("output.")]
    assert [field.get("sensitive") for field in app["fields"] if field["path"] == "input.env[].value"] == [True, None]  # type: ignore[attr-defined]
    assert hidden["fields"][0] == {"path": "input", "change": "update", "sensitive": True}  # type: ignore[index]
    assert (moved["address"], moved["action"], moved["fields"]) == ("terraform_data.new_name", "move", [])


def test_forget_and_no_changes_and_unclear_plans():
    forget = (parse_plan_details(_text("terraform-forget-and-move")).changes or [])[1]
    assert (forget["action"], forget["reason"]) == ("forget", "destroy = false is set in the configuration")
    assert parse_plan_details(_text("tofu-no-changes")) == PlanDetails([], 0)
    for text in ("", "Error: x", _text("terraform-outputs-only"), _plan("") + "Plan: 1 to add"):
        assert parse_plan_details(text).changes is None


def test_forced_replacement_is_marked_only_where_it_is_printed():
    fields = _fields(
        '      ~ ami    = "a" -> "b" # forces replacement\n'
        '      ~ subnets = [ # forces replacement\n          + "s-2",\n            "s-1",\n        ]\n'
        "      ~ disk {\n          ~ size = 8 -> 9\n        }\n"
        '      + "odd.key/x" = true'
    )
    assert fields == [
        {"path": "ami", "change": "update", "before": '"a"', "after": '"b"', "forces_replacement": True},
        {"path": "subnets[]", "change": "add", "after": '"s-2"', "forces_replacement": True},
        {"path": "disk.size", "change": "update", "before": "8", "after": "9"},
        {"path": '["odd.key/x"]', "change": "add", "after": "true"},
    ]


def test_hidden_blocks_and_unreadable_values_are_reported():
    text = _plan(
        "      ~ login {\n"
        "          # At least one attribute in this block is (or was) sensitive,\n"
        "          # so its contents will not be displayed.\n        }\n"
        "      ~ odd = what is this -> that\n"
        f'      ~ long = "{"x" * 600}" -> "y"'
    )
    [change] = parse_plan_details(text).changes or []
    assert change["fields"] == [
        {"path": "login", "change": "update", "sensitive": True},
        {"path": "long", "change": "update", "multiline": True},
    ]
    assert change["fields_omitted"] == 1


@pytest.mark.parametrize(("line", "safe"), [
    ('      ~ password = "aa" -> "bb" # forces replacement', '      ~ password = "***" -> "***" # forces replacement'),
    ('      ~ db_password = "aa" -> (known after apply)', '      ~ db_password = "***" -> (known after apply)'),
    ('      + apiKey = "aa"', '      + apiKey = "***"'),
    ('      + manage_master_user_password = true', '      + manage_master_user_password = true'),
    ('      + secret_arn = "arn:x"', '      + secret_arn = "arn:x"'),
    ('      + http_tokens = "required"', '      + http_tokens = "required"'),
    ('      + command = "run --db-password aabb -v"', '      + command = "run --db-password *** -v"'),
    ('      + url = "postgres://user:aabb@db/x"', '      + url = "postgres://***@db/x"'),
    (r'      + json = "{\"api_key\":\"aabb\",\"b\":1}"', r'      + json = "{\"api_key\":\"***\",\"b\":1}"'),
])
def test_redaction_of_one_line(line, safe):
    assert redact_plan_text(line) == safe


def test_secret_heredocs_and_lists_are_hidden_whole():
    text = (
        "      ~ admin_token = <<-EOT\n            one\n          - two\n          + three\n        EOT\n"
        '      + credentials = [\n          + "four",\n        ]\n      + size = 5'
    )
    assert redact_plan_text(text) == (
        '      ~ admin_token = "***" -> "***"\n      + credentials = "***"\n      + size = 5'
    )


_BODY = "c2FtcGxlLWtleS1ib2R5"
_SHAPES = [
    "Authorization: Bearer sample.bearer.value",
    "Authorization: Basic c2FtcGxlOnNhbXBsZS1wYXNzd29yZA==",
    "authorization = Bearer sample.bearer.value",
    "Authorization: Basic c2FtcGxlOng=",
    f"PRIVATE_KEY=-----BEGIN PRIVATE KEY-----\n{_BODY}\n-----END PRIVATE KEY-----",
    f"-----BEGIN RSA PRIVATE KEY-----\n{_BODY}\n-----END RSA PRIVATE KEY-----",
    "https://user:sample-pass@host/x",
    "token=ghp_" + "a1" * 12,
    "key AKIA" + "A1" * 8,
]


@pytest.mark.parametrize("secret", _SHAPES)
@pytest.mark.parametrize("place", ["heredoc", "string", "error"])
def test_every_secret_shape_the_shared_redactor_knows_stays_hidden(secret, place):
    if place == "heredoc":
        lines = "\n".join(f"            {line}" for line in secret.split("\n"))
        text = f"      + script = <<-EOT\n{lines}\n        EOT\n      + size = 5"
    elif place == "string":
        text = '      + script = "run -H \\"' + secret.replace("\n", "\\n") + '\\" now"\n      + size = 5'
    else:
        text = f"Error: request refused\n\nsent {secret}\n      + size = 5"
    for safe in (redact_plan_text(text), json.dumps(parse_failure_details(text)) if place == "error" else ""):
        for sample in ("sample.bearer", "c2FtcGxl", "sample-pass", "ghp_a1", "AKIAA1"):
            assert sample not in safe
    assert redact_plan_text(text).endswith("      + size = 5")


def test_key_headers_without_an_end_do_not_stall_the_redactor():
    header = "-----BEGIN PRIVATE KEY-----"
    started = time.process_time()
    safe = redact_plan_text(header * 9_000 + "sample-body-----END PRIVATE KEY-----")
    assert time.process_time() - started < 5  # it took 27 seconds
    assert "sample-body" not in safe


def test_bounds_are_counted_and_never_silent():
    many = "\n".join(f"      + f{index} = {index}" for index in range(MAX_PLAN_FIELDS_PER_CHANGE + 7))
    [change] = parse_plan_details(_plan(many)).changes or []
    assert len(change["fields"]) == MAX_PLAN_FIELDS_PER_CHANGE and change["fields_omitted"] == 7  # type: ignore[arg-type]
    block = '  # a_b.c[{}] will be created\n  + resource "a_b" "c" {{\n      + x = "' + "y" * 400 + '"\n    }}\n'
    text = "Terraform will perform the following actions:\n" + "".join(map(block.format, range(600)))
    details = parse_plan_details(text + "Plan: 600 to add, 0 to change, 0 to destroy.")
    assert details.changes and details.omitted == 600 - len(details.changes) > 0
    assert len(json.dumps(details.changes)) < MAX_PLAN_CHANGES_BYTES + 2_000


def _resources(action: str, count: int, *, width: int = 400, name: str = "c") -> str:
    symbol, wording = {"create": ("+", "will be created"), "delete": ("-", "will be destroyed"),
                       "replace": ("-/+", "must be replaced")}[action]
    sign = symbol if symbol in "+-" else "~"
    value = f'"{"y" * width}"' + (' -> "z"' if sign == "~" else "")
    return "".join(
        f'  # a_b.{name}[{index}] {wording}\n{symbol} resource "a_b" "{name}" {{\n      {sign} x = {value}\n    }}\n\n'
        for index in range(count)
    )


def _long_plan(body: str, totals: str) -> str:
    return f"Terraform will perform the following actions:\n\n{body}Plan: {totals}.\n"


@pytest.mark.parametrize(("action", "totals"), [
    ("delete", "700 to add, 0 to change, 1 to destroy"), ("replace", "701 to add, 0 to change, 1 to destroy"),
])
def test_a_late_deletion_or_replacement_stays_in_the_parsed_change_list(action, totals):
    text = _long_plan(_resources("create", 700, width=250) + _resources(action, 1, name="last"), totals)
    details = parse_plan_details(text)
    changes = details.changes or []
    last = changes[-1]
    assert (last["address"], last["action"], len(last["fields"])) == ("a_b.last[0]", action, 1)
    others = [change["address"] for change in changes[:-1]]
    assert others == [f"a_b.c[{index}]" for index in range(len(others))]
    assert details.omitted == 701 - len(changes) > 0


def test_large_deletions_lose_fields_before_a_deletion_is_lost():
    text = _long_plan(_resources("create", 1) + _resources("delete", 400, name="old"), "1 to add, 0 to change, 400 to destroy")
    details = parse_plan_details(text)
    changes = details.changes or []
    assert [change["address"] for change in changes if change["action"] == "delete"] == [
        f"a_b.old[{index}]" for index in range(400)
    ]
    assert details.omitted == 401 - len(changes)
    assert all(len(change["fields"]) + change.get("fields_omitted", 0) == 1 for change in changes)  # type: ignore[arg-type, operator]
    assert changes[0]["fields"] or changes[1]["fields"]
    assert len(json.dumps(changes)) < MAX_PLAN_CHANGES_BYTES + 2_000


def test_unknown_wording_beside_a_deletion_is_counted_as_omitted():
    unknown = "  # a_b.odd will be mutated\n\n"
    details = parse_plan_details(_long_plan(unknown + _resources("delete", 1), "0 to add, 1 to change, 1 to destroy"))
    assert [change["action"] for change in details.changes or []] == ["delete"] and details.omitted == 1
