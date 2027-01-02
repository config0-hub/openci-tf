# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The name and the value of one JSON or YAML record stand on different lines of a plan."""

import json
import time
from pathlib import Path

import pytest

from src.core.terminal_evidence import redact_output_text
from src.domain.engine.plan_details import redact_plan_text
from src.domain.formatters.artifacts import _plan_block, checkpoint_plan, stored_checkpoint_row
from src.domain.engine.plan_details import parse_plan_details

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


# A line break inside a note is text. One between two fields ends a line of the record.
_NOTES = ["Default value: 5\nRotate monthly", "Rotate monthly\nDefault value: 5", "Default value: 5\n# Rotate monthly", "a\r\nb value = 3",
          "Rotate\nvalue: 5", "set value: 1\tnow", "Warning:\nrotate", "x\n  # value: 1", "}, {\n", "- name: x\n  value: 7", "C:\\new\\temp"]
_LAYOUTS = {
    "one line": "[{%s,%s,%s},{%s}]",
    "lines": "[\n  {\n    %s,\n    %s,\n    %s\n  },\n  {\n    %s\n  }\n]",
    "carriage returns": "[{%s,\r\n  %s,\r\n  %s},{\r\n  %s}]",
    "tabs": "[\n\t{\n\t\t%s,\n\t\t%s,\n\t\t%s\n\t},\n\t{\n\t\t%s\n\t}\n]",
}


def _json_record(layout, colon, order, note, secret, port):
    fields = {"n": ("name", "DB_PASS"), "d": ("description", note), "v": ("value", secret)}
    written = [f"{json.dumps(name)}{colon}{json.dumps(value)}" for name, value in map(fields.get, order)]
    text = _LAYOUTS[layout] % (*written, f'"name"{colon}"PORT","value"{colon}{json.dumps(port)}')
    assert json.loads(text)[0]["value"] == secret
    return text


def _shown_plans(attribute):
    """Return what the pull request and the stored run show of a plan."""
    before, after = (_PLANS / "terraform-mixed.txt").read_text().split("      ~ input  = <<-EOT\n", 1)
    plan = f"{before}{attribute}\n{after.split('        EOT\n', 1)[1]}"
    stored = checkpoint_plan(plan)
    changes = parse_plan_details(plan).changes or []
    assert changes
    texts = (
        redact_plan_text(plan),
        _plan_block(plan, title="Plan", full_plan=""),
        str(stored),
        str(stored_checkpoint_row(stored)),
    )
    return texts, json.dumps(changes)


@pytest.mark.parametrize("kind", [int, str])
@pytest.mark.parametrize("order", ["ndv", "vdn", "nvd", "dvn"])
@pytest.mark.parametrize("note", _NOTES)
@pytest.mark.parametrize("colon", [":", ": ", ":\n\t", "\t:\r\n\t"])
@pytest.mark.parametrize("layout", _LAYOUTS)
def test_a_note_with_a_line_break_does_not_end_its_json_record(layout, colon, note, order, kind):
    text = _json_record(layout, colon, order, note, kind(739216), 8081)
    for shown in (text, json.dumps(text), json.dumps(json.dumps(text)), json.dumps({"env": text})):
        shown = redact_output_text(shown)
        assert "73921" not in shown and "8081" in shown
    shown = json.loads(redact_output_text(json.dumps(text)))
    assert shown.count("\n") == text.count("\n")
    if layout == "one line":
        records = json.loads(shown)
        assert [record["value"] for record in records] == ["***", 8081] and records[0]["name"] == "DB_PASS"


@pytest.mark.parametrize("kind", [int, str])
@pytest.mark.parametrize("order", ["ndv", "vdn"])
@pytest.mark.parametrize("colon", [":", ":\n\t"])
@pytest.mark.parametrize("note", _NOTES[:6])
def test_every_view_of_a_plan_hides_the_old_and_the_new_password_beside_a_note(note, colon, order, kind):
    old, new = (
        json.dumps(_json_record("one line", colon, order, note, kind(secret), port)) for secret, port in ((739215, 8080), (739216, 8081))
    )
    for attribute in (
        f"      ~ input  = {old} -> {new}",
        f"      ~ input  = jsonencode(\n          ~ {{\n              ~ env = {old} -> {new}\n            }}\n        )",
    ):
        texts, changes = _shown_plans(attribute)
        assert "73921" not in changes
        for shown in texts:
            assert "73921" not in shown and "8080" in shown and "8081" in shown


@pytest.mark.parametrize("text", [
    "- name:\n    DB_PASS\n  value: 739215\n- name: PORT\n  value: 8081", "- name: DB_PASS\n  value:\n    739215\n- name: PORT\n  value: 8081",
])
def test_yaml_with_carriage_returns_or_inside_a_json_string_hides_the_password(text):
    windows = text.replace("\n", "\r\n")
    for shown in (windows, json.dumps(json.dumps({"env": text})), json.dumps(json.dumps({"env": windows}))):
        shown = redact_output_text(shown)
        assert "739215" not in shown and "8081" in shown
    assert redact_output_text(windows).count("\r\n") == windows.count("\r\n")


def test_a_note_in_a_string_over_two_lines_does_not_keep_the_password():
    text = '[{"name":"DB_PASS","note":"set value: 1\n   # word","value":"739215"}]'
    assert "739215" not in redact_output_text(f"env = {json.dumps(text)}")


@pytest.mark.parametrize("piece", ['\\"', '\\"a\\\\n', '\\n\\"value\\":\\n\\t', '{\\"name\\": \\"DB_PASS\\",\\n\\"value\\": \\"x\\\\ny\\"},', '\\"\\\\\\"\\\\\\\\n'])
def test_many_strings_inside_a_string_take_linear_time(piece):
    started = time.process_time()
    redact_output_text(f'env = "{piece * (100_000 // len(piece))}"')
    assert time.process_time() - started < 10


@pytest.mark.parametrize("piece", ["},{", "[{", '[{"name":\n', '"value":\n', '{"name": "DB_PASS",\n"value": 1},', "['x\n", '["x\n', ': "\\\n',
                                   "- name:\n    x\n", "<<A\n", "{\n  name: DB_PASS,\n  value:\n  x\n", "+ {\n- }\n", '  "name" ', "['name\n", '"value": "5", ', "value: x, ",
                                   '"name": "a",\n', 'name: "a" name: ', '"name": "DB_PASS", "a": {"b": 1},\n', "- note: |\n"])
def test_many_brackets_and_open_quotes_take_linear_time(piece):
    text = '{"name": "DB_PASS", ' + piece * (100_000 // len(piece)) + '"value": 5}'
    started = time.process_time()
    redact_output_text(text)
    assert time.process_time() - started < 10
