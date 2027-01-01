# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The name and the value of one JSON or YAML record stand on different lines of a plan."""

import json
import time
from pathlib import Path

import pytest

from src.core.terminal_evidence import redact_output_text
from src.domain.engine.plan_details import redact_plan_text
from src.domain.formatters.artifacts import checkpoint_plan, stored_checkpoint_row

_PLANS = Path(__file__).parents[1] / "fixtures" / "plan_text"
# {s} is the password and {p} is the port. Both change from the old to the new side of the plan.
_OLD, _NEW = {"s": "739215", "p": "8080"}, {"s": "739216", "p": "8081"}

_RECORDS = {
    "number": '[{"name":"PORT",\n  "value": {p}},{\n  "value":{s},\n  "name": "DB_PASS"}]',
    "string": '[{"name":"PORT",\n  "value": "{p}"},{\n  "value": "{s}",\n  "name": "DB_PASS"}]',
    "name first": '[{"name":"PORT",\n  "value": {p}},{\n  "name": "DB_PASS",\n  "value":{s}}]',
    "spaces": '[ { "name" : "PORT",\n  "value": {p} } , {\n  "value": {s} ,\n  "name": "DB_PASS" } ]',
    "tabs": '[{"name":"PORT",\n\t"value": {p}},{\n\t"value":{s},\n\t"name": "DB_PASS"}]',
    "password first": '[{\n  "name": "DB_PASS",\n  "value": {s}},{\n  "name": "PORT",\n  "value": {p}}]',
    "own lines": '[{"name":"PORT",\n  "value": {p}},{\n  "value":\n    {s},\n  "name":\n    "DB_PASS"},{\n  "name": "ZONE"}]',
    "value before a bracket": '[{\n  "name": "DB_PASS",\n  "value":\n    {s}},{\n  "name": "PORT",\n  "value": {p}}]',
    "value at the left": '[{"name": "DB_PASS",\n  "value":\n  "{s}"},{\n  "name": "PORT",\n  "value": {p}}]',
    "note with a line break": '- "value": {p}\n  "name": "PORT"\n  "note": "a\\n# b"\n- "n # 0": "c"\n  "value": {s}\n  "name": "DB_PASS"',
    "inner object": 'env: [{name: PORT,\n  value: {p}}, {value: {s},\n  note: {a: {}},\n  name: "DB_PASS"}]',
    "inner brackets": '[{\n  "name": "DB_PASS",\n  "tags": {"a": [1]},\n  "value": "},{ {s}"},{\n  "name": "PORT",\n  "value": {p}}]',
    "words": "env: [{\n  name: DB_PASS,\n  value: abc{s}},{\n  name: PORT,\n  value: {p}}]",
    "message": 'sent: bad value [{"name":"PORT",\n  "value": {p}},{\n  "value":{s},\n  "name": "DB_PASS"}]',
    "name below": "- name:\n    DB_PASS\n  value: {s}\n- name: PORT\n  value: {p}",
    "name below, value first": "- value: {s}\n  name:\n    DB_PASS\n- value: {p}\n  name:\n    PORT",
    "both below": "- name: # the login\n  # of the app\n    'DB_PASS' # old\n  value:\n    {s}\n- name:\n    PORT\n  value:\n    {p}",
    "name in a block": "- name: >-\n    DB_PASS\n  value: {s}\n- name: |\n    PORT\n  value: {p}",
    "record below a name": "- key:\n    name: DB_PASS\n    value: {s}\n- name: PORT\n  value: {p}",
    "two lines": '[{"name":"DB_PASS","note":"a\n   # word","value":"{s}"}, {\n  "name":"PORT","value":"{p}"}]',
    "two lines, single": "[{'name':'DB_PASS','note':'a\n   # word','value':'{s}'}, {\n  'name':'PORT','value':'{p}'}]",
    "two lines and a comment": 'env: [{"name":"DB_PASS","note":"a\n   # word", # {x}\n  "value":"{s}"}, {\n  "name":"PORT","value":"{p}"}]',
    "two lines with a bracket": '[{"name":"DB_PASS","note":"a\n  } b","value":"{s}"}, {\n  "name":"PORT","value":"{p}"}]',
    "quoted hash and a comment": 'env: [{"note": "[ # ]", # }, {\n  "name": "DB_PASS", # }, {\n# }, {\n  "value": {s}},{\n  "n # 0": "u", "value": {p},"name": "PORT"}]',
    "words in a note": '- "name": "DB_PASS"\n  "note": "name: \\"Q\\" # v" # }, {\n  "value": {s} # }, {\n- "n # 0": "[ # ]"\n  "value": {p}\n  "name": "PORT"',
    "text with brackets": "- note: a {\n  name: DB_PASS\n  zone: b }, {\n  value: a},{b{s}\n- name: PORT\n  value: {p}",
    "two lines before a record": 'env: [{value: "{p}",\n  name: "PORT",\n  note: \'a\n  } b\'}, {name: # c\n    "DB_PASS",\n  value: "{s}"}]',
    "block with dashes": "- name: 'DB_PASS'\n  note: |\n    ---\n  value: '{s}'\n  tags: [1, {b: 2}]\n- name: PORT\n  value: '{p}'",
    "blocks with brackets": "- name: PORT\n  value: {p}\n  note: |\n    { b\n    a, b\n- name: DB_PASS\n  note: |\n    },{\n    a, b\n  value: {s}",
    "stray quote": "note: |\n  'tis rotated\nenv: [{\"name\": \"DB_PASS\", # the apps' {x}\n  \"value\": \"{s}\"}]\nport: {p}",
}


def _fill(text, values):
    return text.replace("{s}", values["s"]).replace("{p}", values["p"])


def _plan(text, tool, changed):
    """Put the text into the string of a printed plan, with an old and a new side or with a new one only."""
    lines = []
    for line in text.split("\n"):
        old, new = _fill(line, _OLD), _fill(line, _NEW)
        lines += [f"- {old}", f"+ {new}"] if changed and old != new else [f"  {new}"]
    before, after = (_PLANS / f"{tool}-mixed.txt").read_text().split("      ~ input  = <<-EOT\n", 1)
    body = "".join(f"          {line}\n" for line in lines)
    return f"{before}      {'~' if changed else '+'} input  = <<-EOT\n{body}        EOT{after.split('        EOT', 1)[1]}"


@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("tool", ["terraform", "tofu"])
@pytest.mark.parametrize("text", _RECORDS.values(), ids=_RECORDS)
def test_a_plan_hides_the_password_and_keeps_the_next_record(text, tool, changed):
    plan = _plan(text, tool, changed)
    stored = checkpoint_plan(plan)
    for shown in (redact_plan_text(plan), redact_output_text(plan), str(stored), str(stored_checkpoint_row(stored))):
        assert "73921" not in shown and "***" in shown and "8081" in shown
        assert ("8080" in shown) == changed
    assert redact_plan_text(plan).count("\n") == plan.count("\n")


@pytest.mark.parametrize("start", [7, 98])
@pytest.mark.parametrize("text", _RECORDS.values(), ids=_RECORDS)
def test_a_scan_hides_the_password_and_keeps_the_next_record(text, start):
    text = _fill(text, _NEW)
    numbered = "\n".join(f"{at:3}   {line}" for at, line in enumerate(text.split("\n"), start))
    for shown in (redact_output_text(text), redact_output_text(numbered), redact_output_text(json.dumps(text))):
        assert "73921" not in shown and "8081" in shown
    assert redact_output_text(numbered).count("\n") == text.count("\n")


def test_the_brackets_around_a_password_stay():
    text = '[{"name":"PORT",\n  "value": 8081},{\n  "value":739215,\n  "name": "DB_PASS"}]'
    assert json.loads(text)
    assert redact_output_text(text) == redact_plan_text(text) == text.replace("739215", '"***"')


@pytest.mark.parametrize("text", [
    "- name:\n    - token\n  value: 5", "- name:\n    zone: 1\n  value: 5", "- name:\n    PORT\n  value: 5",
    '[{\n  "name": "secret_arn"},{\n  "name": "PORT",\n  "value": 5}]', "- name:\n    token\n- name: PORT\n  value: 5",
])
def test_what_is_no_secret_name_hides_nothing(text):
    assert redact_output_text(text) == redact_plan_text(text) == text


@pytest.mark.parametrize("text", [
    '  [{\n    "name": "DB_PASS",\n-   "value": 739215},{\n+   "value": 739216},{\n    "name": "PORT"}]',
    '  env: [{\n    "name": "PORT",\n-   "value": 8080}, {\n-   "value": 739215, # old\n+   "value": 8081}, {\n+   "value": 739216, # old\n    "name": "API_TOKEN"}]',
    "  env: [{\n    name: DB_PASS,\n-   value: abc739215}, {\n-   value: 1,\n+   value: abc739216}, {\n+   value: 2,\n    name: PORT}]",
])
def test_a_bracket_on_one_side_of_a_change_does_not_end_the_record_of_the_other_side(text):
    assert "73921" not in redact_output_text(text) and "73921" not in redact_plan_text(text)


@pytest.mark.parametrize("text", [
    'env: [{"name": PORT,\n  "value": 8081},{"value": "739215",\n  "name": DB_PASS}]',
    'env: [{name: "PORT",\n  value: 8081},{"value": abc739215,\n  "name": API_TOKEN}]',
    'env: [{"name": "PORT",\n  "value":\n  8081},{"value":\n    abc739215,\n  "note": "a }",\n  "name": API_TOKEN}]',
])
def test_a_record_that_no_rule_reads_stays_hidden_with_the_one_before_it(text):
    assert "739215" not in redact_output_text(text) and "739215" not in redact_plan_text(text)


@pytest.mark.parametrize("piece", ["},{", "[{", '[{"name":\n', '"value":\n', '{"name": "DB_PASS",\n"value": 1},', "['x\n", '["x\n', ': "\\\n',
                                   "- name:\n    x\n", "<<A\n", "{\n  name: DB_PASS,\n  value:\n  x\n", "+ {\n- }\n", '  "name" ', "['name\n", '"value": "5", ', "value: x, ",
                                   '"name": "a",\n', 'name: "a" name: ', '"name": "DB_PASS", "a": {"b": 1},\n', "- note: |\n"])
def test_many_brackets_and_open_quotes_take_linear_time(piece):
    text = '{"name": "DB_PASS", ' + piece * (100_000 // len(piece)) + '"value": 5}'
    started = time.process_time()
    redact_output_text(text)
    assert time.process_time() - started < 10
