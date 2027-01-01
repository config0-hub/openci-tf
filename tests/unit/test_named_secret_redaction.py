# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Values under names such as DB_PASS and SLACK_WEBHOOK_URL stay hidden in plans, errors and scan output.

A failed check names the case and never prints the text itself.
"""
from __future__ import annotations

import itertools
import json
import re
import time

import pytest

from src.core.terminal_evidence import names_a_secret, redact_and_bound_terminal_evidence, redact_output_text
from src.domain.engine.failure_details import parse_failure_details
from src.domain.engine.plan_details import parse_plan_details, redact_plan_text
from src.domain.formatters.artifacts import _plan_block, checkpoint_plan, stored_checkpoint_row

_OLD = "-".join(("fake", "older", "sample"))
_NEW = "-".join(("fake", "newer", "sample"))
_HOOK = "https://hooks.slack.com/" + "/".join(("services", "T0FAKE", "B0FAKE", _NEW))
_NAMES = ("DB_PASS", "db-pass", "dbPass", "DB_PASS_2", "DB_PASS_OLD", "pass", "DB_PASSWORD", "SLACK_WEBHOOK_URL", "webhookUrl",
          "DB_PWD", "db-pwd", "dbPwd", "MYSQL_PWD")
_TEXTS = {
    **{f"assign {name}": f"{name}={_NEW}" for name in _NAMES},
    **{f"json {name}": json.dumps({name: f"{_NEW} {_NEW}"}) for name in _NAMES},
    "export": f'export DB_PASS="{_NEW} {_NEW}"',
    "single quotes": f"DB_PASS='{_NEW} {_NEW}'",
    "comma": f"DB_PASS=a,{_NEW}",
    "commas": f"DB_PASS=,a,,{_NEW},{_NEW}",
    "comma after password": f"password=a,{_NEW}",
    "record": json.dumps({"name": "DB_PASS", "value": f"{_NEW} {_NEW}"}),
    "record without spaces": json.dumps({"name": "DB_PASS", "value": _NEW}, separators=(",", ":")),
    "record with a field between": json.dumps({"name": "DB_PASS", "type": "x", "value": _NEW}),
    "record of a tag": json.dumps({"Key": "db-pwd", "Value": _NEW}),
    "record in hcl": f'{{ name = "DB_PASS", value = "{_NEW}" }}',
    "record single quotes": str({"name": "DB_PASS", "value": _NEW}),
    "record escaped": json.dumps(json.dumps({"name": "DB_PASS", "value": f'x"{_NEW}'}))[1:-1],
    "record in a value": json.dumps({"name": "config", "value": json.dumps({"name": "DB_PASS", "value": _NEW})}),
    "yaml": f"db_pass: {_NEW}",
    "escaped json": json.dumps(json.dumps({"DB_PASS": f"{_NEW} {_NEW}"}))[1:-1],
    "escaped json with a quote": json.dumps(json.dumps({"DB_PASSWORD": f'x"{_NEW}'}))[1:-1],
    "flag": f"run --db-pass {_NEW}",
    "flag double quotes": f'run --password "{_NEW} {_NEW}" --verbose',
    "flag single quotes": f"run --password '{_NEW} {_NEW}' --verbose",
    "flag escaped quotes": f'run --password \\"{_NEW} {_NEW}\\" --verbose',
    "flag equals": f'run --password="{_NEW} {_NEW}" --verbose',
    "flag in a list": f'["run", "--password", "{_NEW}", "--verbose"]',
    "flag in a list with a dash": f'["run", "--password", "-{_NEW}", "--verbose"]',
    "flag in a list with two dashes": f'["run", "--password", "--{_NEW}!{_NEW}", "--verbose"]',
    "flag in an escaped list": f'[\\"run\\", \\"--password\\", \\"-{_NEW}\\", \\"--verbose\\"]',
    "comma and space": f"DB_PASS=a, {_NEW}",
    "comma and quote": f'DB_PASS=a,"{_NEW} {_NEW}"',
    "comma, space and quote": f'DB_PASS=a, "{_NEW} {_NEW}"',
    "comma and word=": f"DB_PASS=a,{_NEW}=x",
    "quote inside": f'DB_PASS=a"{_NEW}',
    "single quote inside": f"password=a'{_NEW}",
    "connection": f"Server=db;Uid=app;Pwd={_NEW};Database=x",
    "connection with spaces": f"Data Source=db; User Id=app; Pwd = a {_NEW}, {_NEW} ; Database=x",
    "connection in capitals": f"DRIVER=x;SERVER=db;UID=app;PWD=/{_NEW}",
    "connection of a login": f"host=db;user=app;pwd={_NEW}",
    "connection single quotes": f"Server=db;Pwd='{_NEW};{_NEW}';Database=x",
    "connection double quotes": f'Server=db;Pwd="{_NEW};{_NEW}";Database=x',
    "connection with a quote inside": f"Server=db;Pwd=a'{_NEW};Database=x",
    "record with wide spaces": f'{{"name": "DB_PASS",{" " * 400}"value": "{_NEW}"}}',
    "slack": f"POST {_HOOK}: 404",
    "discord": "POST https://discord.com/api/webhooks/123/" + _NEW,
    "teams": "POST https://fake.webhook.office.com/webhookb2/" + _NEW,
}
_each_text = pytest.mark.parametrize("text", _TEXTS.values(), ids=_TEXTS)


def _check_hidden(*shown: object, case: object = "") -> None:
    text = " ".join(item if isinstance(item, str) else json.dumps(item) for item in shown)
    if any(part in text for part in ("older", "newer", "B0FAKE")):
        pytest.fail(f"a secret is visible {case}", pytrace=False)


def _plan(body: str) -> str:
    return (
        "Terraform will perform the following actions:\n\n"
        f'  # a_b.c will be updated in-place\n  ~ resource "a_b" "c" {{\n{body}\n    }}\n\n'
        "Plan: 0 to add, 1 to change, 0 to destroy.\n"
    )


@pytest.mark.parametrize("name", _NAMES)
def test_both_sides_of_a_plan_value_are_hidden_and_marked(name):
    text = _plan(
        f'      ~ {name} = "{_OLD}" -> "{_NEW}"\n'
        f'      ~ env = [\n          ~ {{\n              ~ name  = "{name}" -> "db_name"\n'
        f'              ~ value = "{_OLD}" -> "{_NEW}"\n            }},\n        ]\n'
        '      ~ size = 1 -> 2'
    )
    details = parse_plan_details(text)
    _check_hidden(redact_plan_text(text), details.changes)
    [change] = details.changes or []
    assert details.omitted == 0 and "fields_omitted" not in change
    fields = {field["path"]: field for field in change["fields"]}  # type: ignore[attr-defined]
    assert fields[name] == {"path": name, "change": "update", "sensitive": True}
    assert fields["env[].value"] == {"path": "env[].value", "change": "update", "sensitive": True}
    assert fields["size"] == {"path": "size", "change": "update", "before": "1", "after": "2"}


@_each_text
def test_every_way_to_write_a_named_secret_is_hidden(text):
    heredoc = f"      ~ script = <<-EOT\n          + {text}\n        EOT"
    string = f'      ~ script = "old" -> {json.dumps(text)}'
    for body in (heredoc, string):
        _check_hidden(redact_plan_text(_plan(body)), parse_plan_details(_plan(body)).changes)
    error = f"Error: refused {text}\n\n  on main.tf line 3:\n\nsent {text}\n"
    details = parse_failure_details(error)
    assert details is not None
    assert (details["file"], details["line"], details["error_count"]) == ("main.tf", 3, 1)
    _check_hidden(details, redact_and_bound_terminal_evidence(text))


@_each_text
def test_scan_output_is_hidden_and_keeps_its_lines(text):
    scan = f"Result #1 HIGH Secret is in the clear\n  main.tf:3-5\n   4    {text}\n   5    size = 5\n  ID aws-ssm-no-secret\n"
    safe = redact_output_text(scan)
    _check_hidden(safe)
    before, after = scan.split(f"   4    {text}\n")
    assert safe.startswith(before) and safe.endswith(after)
    assert redact_output_text(safe) == safe


_RECORD = '{"name":"DB_PASS","value":"%s"}'


@pytest.mark.parametrize(("text", "expected"), [
    (f'[{_RECORD % _NEW},{{"name":"SIZE","value":"5"}}]', f'[{_RECORD % "***"},{{"name":"SIZE","value":"5"}}]'),
    (f'[{{"name":"SIZE","value":"5"}},{_RECORD % _NEW}]', f'[{{"name":"SIZE","value":"5"}},{_RECORD % "***"}]'),
    (f'[{{"value":"{_NEW}","name":"DB_PASS"}},{{"value":"5","name":"SIZE"}}]',
     '[{"value":"***","name":"DB_PASS"},{"value":"5","name":"SIZE"}]'),
    ('{"name":"DB_PASS","value":12345}', '{"name":"DB_PASS","value":"***"}'),
    (f"DB_PASS=a,{_NEW},size=5,zone=b", "DB_PASS=***,size=5,zone=b"),
    (f"DB_PASS=a,{_NEW}, size=5", "DB_PASS=***, size=5"),
    (f"password=a,{_NEW},size: 5", "password=***,size: 5"),
    (f"DB_PASS=a,{_NEW}== size=5", "DB_PASS=*** size=5"),
    (f'{{DB_PASS=a, {_NEW}, "size": 5}}', '{DB_PASS=***, "size": 5}'),
    (f'["DB_PASS={_NEW}", "SIZE=5"]', '["DB_PASS=***", "SIZE=5"]'),
    (f'["DB_PASS=a,{_NEW},","SIZE=5"]', '["DB_PASS=***,","SIZE=5"]'),
    (f"Server=db;Uid=app;Pwd={_NEW};Database=x", "Server=db;Uid=app;Pwd=***;Database=x"),
    (f"Password=a {_NEW};Server=db", "Password=***;Server=db"),
    (f'["--password", "-{_NEW}", "--size", "5"]', '["--password", "***", "--size", "5"]'),
])
def test_what_stands_beside_a_secret_is_kept(text, expected):
    for shown in (redact_output_text(text), redact_plan_text(text), redact_and_bound_terminal_evidence(text)):
        _check_hidden(shown)
        assert shown == expected


def _fields(body: str) -> list[tuple[object, ...]]:
    text = _plan(body)
    _check_hidden(redact_plan_text(text), redact_output_text(text), redact_and_bound_terminal_evidence(body))
    assert redact_plan_text(text).count("\n") == redact_output_text(text).count("\n") == text.count("\n")
    [change] = parse_plan_details(text).changes or []
    _check_hidden(change)
    assert "fields_omitted" not in change
    fields: list[dict[str, object]] = change["fields"]  # type: ignore[assignment]
    return [(field["change"], "***" if field.get("sensitive") else field.get("before"), field.get("after")) for field in fields]


@pytest.mark.parametrize("name", ["DB_PWD", "DB_PASSWORD", "password"])
def test_the_value_after_an_arrow_is_hidden_outside_a_plan_too(name):
    for values, kept in (
        (f'"{_OLD}" -> "{_NEW}"', ""), (f'null -> "{_NEW}"', ""), (f'"{_OLD}" -> (known after apply)', "(known after apply)"),
    ):
        text = f"changed {name} = {values}"
        details = parse_failure_details(f"Error: {text}\n\n  on main.tf line 3:\n\nsent {text}\n")
        assert details is not None
        for shown in (redact_output_text(text), redact_and_bound_terminal_evidence(text), details["summary"], details["detail"]):
            _check_hidden(shown, case=values)
            assert str(shown).endswith(kept)


def test_a_flag_and_its_value_on_two_plan_lines():
    pad = "\n          "
    add = pad.join(("", '+ "--user",', '+ "bob",', '+ "--password",', f'+ "{_NEW}",', '+ "--verbose",', '+ "last",'))
    assert _fields(f"      + args = [{add}\n        ]") == [
        ("add", None, f'"{word}"') if word else ("add", "***", None)
        for word in ("--user", "bob", "--password", "", "--verbose", "last")
    ]
    # The flag did not change, and its value did.
    update = pad.join(("", '  "--password",', f'- "{_OLD}",', f'+ "{_NEW}", # forces replacement', '+ "last",'))
    assert _fields(f"      ~ args = [{update}\n        ]") == [
        ("remove", "***", None), ("add", "***", None), ("add", None, '"last"')]
    # Old and new lines alternate.
    mixed = pad.join(("", '- "--password",', '+ "--db-pwd",', f'- "{_OLD}",', f'+ "{_NEW}",', '- "last",'))
    assert _fields(f"      ~ args = [{mixed}\n        ]")[2:] == [
        ("remove", "***", None), ("add", "***", None), ("remove", '"last"', None)]
    # Only the old side is a secret flag. A note stands after it.
    sides = pad.join(("", '~ "--password" -> "--user", # forces replacement', f'~ "{_OLD}" -> "bob",'))
    assert '~ "***" -> "bob",' in redact_plan_text(_plan(f"      ~ args = [{sides}\n        ]"))
    _fields(f"      ~ args = [{sides}\n        ]")
    # Only the new side is a secret flag, and only the new value is a secret.
    sides = pad.join(("", '~ "--user" -> "--password",', f'~ "bob" -> "{_NEW}",', '~ "a" -> "b",'))
    assert '~ "bob" -> "***",' in redact_plan_text(_plan(f"      ~ args = [{sides}\n        ]"))
    assert _fields(f"      ~ args = [{sides}\n        ]")[1:] == [("update", "***", None), ("update", '"a"', '"b"')]


@pytest.mark.parametrize(("first", "last"), [
    ("db://h?password=", ""), ("run --password=", ""), ("run password='abc", "the users' data"), ("run --password 'abc", "the users' data"),
])
def test_a_string_that_ends_at_a_secret_name_does_not_hide_the_lines_after_it(first, last):
    assert [field[0] for field in _fields(f'      + cmd = "{first}"\n      + size = 1\n      + note = "{last}"\n      + end = "x"')] == ["add"] * 4
    heading = '  # a_b.gone will be destroyed\n  - resource "a_b" "gone" {\n'
    text = _plan(f'      + cmd = "{first}"').replace("Plan: 0 to add, 1 to change, 0", f'{heading}      - note = "{last}" -> null\n    }}\n\nPlan: 0 to add, 1 to change, 1')
    assert heading in redact_plan_text(text)
    details = parse_plan_details(text)
    assert [(change["address"], change["action"]) for change in details.changes or []][1:] == [("a_b.gone", "delete")]


def test_a_flag_and_its_value_in_a_yaml_list():
    text = f'args:\n  - "--password"\n  - "-{_NEW}"\n  - "last"\n'
    for shown in (redact_output_text(text), redact_plan_text(text)):
        assert shown == 'args:\n  - "--password"\n  - "***"\n  - "last"\n'


@pytest.mark.parametrize("value", [
    f"host=db password={_NEW}", f"host=db DB_PASS={_NEW}", f"Server=db;Pwd={_NEW}", f"DB_PASS=a, {_NEW}",
])
def test_a_plan_value_that_ends_in_a_secret_keeps_its_quote_and_its_field(value):
    shown = f'"{value.partition("=" + _NEW)[0]}=***"' if "a, " not in value else '"DB_PASS=***"'
    assert _fields(f'      ~ cmd = "{value}" -> "{value}"\n      ~ size = 1 -> 2') == [
        ("update", shown, shown), ("update", "1", "2")]


@pytest.mark.parametrize("start", ['["run", "--password", ', "run --password ", "run --password=", '["--password",\n  '])
@pytest.mark.parametrize("value", [f"a\n  {_NEW}", f"-a\n\n]{_NEW}\n{_NEW}", f"\n}}\n  {_NEW}"])
def test_a_flag_value_of_several_lines_is_hidden(start, value):
    end = ', "last"]\nsize = 5\n' if start.startswith("[") else ' --last\nsize = 5\n'
    text = f'{start}"{value}"{end}'
    for shown in (redact_output_text(text), redact_plan_text(text)):
        _check_hidden(shown)
        assert shown.endswith(end) and shown.count("\n") == text.count("\n")
    _check_hidden(redact_and_bound_terminal_evidence(text))
    body = "\n".join(f"                {line}" for line in text.split("\n"))
    assert _fields(f"      ~ script = <<-EOT\n{body}\n        EOT\n      ~ size = 1 -> 2")[1:] == [("update", "1", "2")]


_YAML = {
    "plain": (f"- name: DB_PASS\n  value: a, {_NEW}'s \"{_NEW}\" b\n", "- name: DB_PASS\n  value: ***\n"),
    "quoted": (f"- name: \"DB_PASS\"\n  value: '{_NEW}'\n", "- name: \"DB_PASS\"\n  value: '***'\n"),
    "value first": (f"- value: {_NEW}\n  name: DB_PASS\n", "- value: ***\n  name: DB_PASS\n"),
    "wide": (f"- name: DB_PASS{' ' * 400}\n  value:{' ' * 400}{_NEW}\n",
             f"- name: DB_PASS{' ' * 400}\n  value:{' ' * 400}***\n"),
    "comment": (f"- name: DB_PASS # of the app\n  value: {_NEW}\n", "- name: DB_PASS # of the app\n  value: ***\n"),
    "block": (f"- name: DB_PASS\n  value: |-\n    {_NEW}\n\n    }}{_NEW}\n", "- name: DB_PASS\n  value: |-\n    ***\n\n    ***\n"),
    "next line": (f"- name: DB_PASS\n  value: a\n    {_NEW}\n", "- name: DB_PASS\n  value: ***\n    ***\n"),
    "field between": (f"- name: DB_PASS\n  meta:\n    name: x\n    value: y\n  value: {_NEW}\n",
                      "- name: DB_PASS\n  meta:\n    name: x\n    value: y\n  value: ***\n"),
    "reference": ("- name: DB_PASS\n  valueFrom:\n    secretKeyRef:\n      name: db-pass\n      key: password\n",) * 2,
    "empty": ('- name: DB_PASS\n  value: ""\n',) * 2,
}


@pytest.mark.parametrize(("entry", "expected"), _YAML.values(), ids=_YAML)
def test_an_environment_entry_in_yaml_hides_its_value_and_no_other(entry, expected):
    before, after = "image: x\nenv:\n- name: SIZE\n  value: 5\n", "- name: ZONE\n  value: b\n- value: 6\n  name: COUNT\nport: 7\n"
    text = before + entry + after
    assert redact_output_text(text) == redact_plan_text(text) == before + expected + after
    _check_hidden(redact_and_bound_terminal_evidence(entry))
    lines = [f"                {line}".rstrip() for line in text.splitlines()]
    body = "\n".join(["      ~ values = [", "          ~ <<-EOT", *lines, "            EOT,", "        ]", "      ~ size = 1 -> 2"])
    assert _fields(body)[-1] == ("update", "1", "2")
    numbered = "".join(f"  {number:3}   {line}\n" for number, line in enumerate(text.splitlines(), 1))
    _check_hidden(redact_output_text(numbered))
    assert "value: 5\n" in redact_output_text(numbered) and "value: 6\n" in redact_output_text(numbered)


_NUMBERS = {
    "only line": (" |-\n    739215", " |-\n    ***"),
    "one digit": (" >\n    7", " >\n    ***"),
    "seven digits": (" |\n    0073921", " |\n    ***"),
    "first line": (" |-\n    739215\n    more", " |-\n    ***\n    ***"),
    "middle line": (" |-\n    a\n\n    739215\n\n    b", " |-\n    ***\n\n    ***\n\n    ***"),
    "last line of a plain value": (" a\n    739215", " ***\n    ***"),
    "next line": ("\n    739215", "\n    ***"),
    "like a source line": (" |-\n    12: a\n    13 | b\n    14 - c\n    15:", " |-\n    ***\n    ***\n    ***\n    ***"),
}


@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize("name_first", [True, False])
@pytest.mark.parametrize(("value", "hidden"), _NUMBERS.values(), ids=_NUMBERS)
def test_a_number_in_a_yaml_value_is_not_a_line_number(value, hidden, name_first, quote):
    def entry(name, value):
        fields = [f"{quote}name{quote}: {quote}{name}{quote}", f"{quote}value{quote}:{value}"]
        return "- {}\n  {}\n".format(*(fields if name_first else reversed(fields)))

    before, after = entry("ZONE", " |-\n    555"), entry("SIZE", " |-\n    888") + entry("COUNT", " 6")
    text, expected = (before + entry("DB_PASS", part) + after for part in (value, hidden))
    assert redact_output_text(text) == redact_plan_text(text) == expected
    assert redact_output_text(json.dumps(text)) == json.dumps(expected)


_CODE = "739215"


def _entry(name, value, name_first, lead=""):
    fields = [f"name: {name}", f"value:{value}"]
    return "- " + "\n  ".join([*([lead] if lead else []), *(fields if name_first else reversed(fields))])


@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize("port", ["8081", "'8081'", '"8081"'])
@pytest.mark.parametrize("lead", ["", "env: prod"])
@pytest.mark.parametrize("style", [" {}", "\n    {}", " |-\n    {}", " >-\n    {}"])
def test_the_entries_beside_a_password_in_yaml_keep_their_values(style, lead, port, quote):
    """The password has no quotes, so once it is hidden only the list itself keeps the entries apart."""
    for place, *firsts in itertools.product(range(3), *[(True, False)] * 3):
        def entries(code):
            shown = [("PORT", f" {port}"), ("ZONE", f" {port.replace('8081', '8082')}")]
            shown.insert(place, ("DB_PASS", style.format(code)))
            return [_entry(f"{quote}{name}{quote}", value, first, lead) for (name, value), first in zip(shown, firsts)]

        text, expected = "\n".join(entries(_CODE)), "\n".join(entries("***"))
        assert redact_output_text(text) == redact_plan_text(text) == expected
        assert redact_output_text(json.dumps(text)) == json.dumps(expected)
        failure = json.dumps(parse_failure_details(f"Error: refused\n\n{text}"))
        assert _CODE not in failure
        # The message is one line, so an entry that starts with another field can still lose its harmless value.
        assert lead or ("8081" in failure and "8082" in failure)
        pair = f"{json.dumps(text)} -> {json.dumps(text.replace('808', '909'))}"
        assert redact_output_text(pair) == f"{json.dumps(expected)} -> {json.dumps(expected.replace('808', '909'))}"
        mapping, hidden = ("\n".join(f"k{at}:\n  {item[2:]}" for at, item in enumerate(items))
                           for items in (entries(_CODE), entries("***")))
        assert redact_output_text(mapping) == redact_plan_text(mapping) == hidden


@pytest.mark.parametrize("number", ["{:3}   ", "{}   ", "{:4}: ", "{} | ", "{:3} │ "])
@pytest.mark.parametrize("start", [5, 6, 7, 8, 9, 97])
def test_a_numbered_scan_keeps_the_values_beside_a_password(number, start):
    for firsts in itertools.product((True, False), repeat=3):
        text, expected = ("\n".join(f"{number.format(at)}{line}" for at, line in enumerate("\n".join(
            _entry(f'"{name}"', value, first)
            for (name, value), first in zip((("PORT", ' "8081"'), ("DB_PASS", f" |-\n    {code}"), ("ZONE", ' "8082"')), firsts)
        ).split("\n"), start)) for code in (_CODE, "***"))
        assert redact_output_text(text) == expected


@pytest.mark.parametrize("text", [
    # Each line of a removed block has a dash, and the values of a plan have no colon.
    f'  - env {{\n      - name = "DB_PASS" -> null\n      - kind = "x" -> null\n      - value = "{_CODE}" -> null\n    }}',
    json.dumps({"name": "DB_PASS", "description": "the value: foo", "value": _CODE}),
    json.dumps({"name": "DB_PASS", "description": "the value: *** x", "value": _CODE}),
    json.dumps({"name": "DB_PASS", "description": "see - name: x", "value": _CODE}),
    json.dumps({"name": "DB_PASS", "description": "a\n- key: b\n- key: c", "value": _CODE}),
    f'- name: "DB_PASS"\n  tags:\n  - a: 1\n  - b: 2\n  value: "{_CODE}"',
    f'- value: "{_CODE}"\n  tags:\n    - a: 1\n    - b: 2\n  name: "DB_PASS"',
    f'- name: "DB_PASS"\n  note: |-\n    - a: 1\n    - b: 2\n  value: "{_CODE}"',
    # One map without a list. The dash and the plus are plan markers.
    f'  name: "DB_PASS"\n- kind: a\n+ kind: b\n  value: "{_CODE}"',
    f'- name: "OLD_PASS"\n- kind: a\n+ name: "DB_PASS"\n+ kind: b\n  value: "{_CODE}"',
    # A changed first line: both values have the unchanged name after them.
    f'  - name: "API_PASS"\n    kind: a\n- - id: 1\n-   value: {_CODE}\n+ - value: {_CODE}\n    name: "DB_PASS"',
    f'+ - id: 1\n+   value: {_CODE}\n- - value: {_CODE}\n    name: "DB_PASS"',
])
def test_a_record_does_not_end_before_its_value(text):
    for shown in (redact_output_text(text), redact_plan_text(text)):
        assert _CODE in text and _CODE not in shown and shown.count("\n") == text.count("\n")


@pytest.mark.parametrize("note", ["see - name: x", "- name: x", "the value: *** x", "value: *** x", "it's - key: x", 'a "b - name: x'])
@pytest.mark.parametrize("name_first", [True, False])
def test_text_like_a_yaml_field_in_a_string_does_not_end_a_record(note, name_first):
    record = {"name": "DB_PASS", "note": note, "value": _CODE}
    record = record if name_first else dict(reversed(record.items()))
    hcl = "{ " + ", ".join(f"{name} = {json.dumps(value)}" for name, value in record.items()) + " }"
    yaml = '- name: "DB_PASS"\n  tags:\n    - name: x\n  value: "%s"' % _CODE
    texts = [str(record), json.dumps(record), hcl, json.dumps({"config": yaml}),
             " ".join(f"{name}: {value!r}" for name, value in record.items()), yaml.replace("\n", " ")]
    for text in [*texts, *map(json.dumps, texts)]:
        assert _CODE not in redact_output_text(text) and _CODE not in redact_plan_text(text)
        assert _CODE not in str(redact_and_bound_terminal_evidence(text))


# {note} stands beside the password and beside the port. {a} is the password and {port} is the port.
_NOTED = {
    "one line": """env: [{{"name": "DB_PASS", "note": "{note}", "value": "{a}"}}, {{"name": "PORT", "note": "{note}", "value": "{port}"}}]""",
    "value first": """env: [{{"value": "{a}", "note": "{note}", "name": "DB_PASS"}}, {{"value": "{port}", "note": "{note}", "name": "PORT"}}]""",
    "single quotes": """env: [{{'name': 'DB_PASS', 'note': 'it''s {note}', 'value': '{a}'}}, {{'name': 'PORT', 'value': '{port}'}}]""",
    "several lines": """{{\n  "name": "DB_PASS",\n  "note": "{note}",\n  "value": "{a}"\n}},\n{{\n  "name": "PORT",\n  "value": "{port}"\n}}""",
    "in a string": r"""env: "[{{\"name\": \"DB_PASS\", \"note\": \"{note}\", \"value\": \"{a}\"}}]"
port: {port}""".replace(r"\n", "\n"),
    "in single quotes": """env: '[{{"name": "DB_PASS", "note": "{note}", "value": "{a}"}}]'\nport: {port}""",
    "list": """env: [{{"name": "DB_PASS", "notes": ["{note}", "x"], "value": "{a}"}}, {{"name": "PORT", "value": "{port}"}}]""",
}
# {c} is an ordinary comment in any column. #{a} is part of the password. "password: #x" on one line stays hidden.
_COMMENTED = {
    "left": "DB_PASS:\n{c}\n  {a}",
    "same column": "DB_PASS:\n  {c}\n  {a}",
    "right": "DB_PASS:\n      {c}\n  {a}",
    "many": "app:\n  db:\n    DB_PASS: # of: the app\n{c}\n\n        {c}\n  {c}\n      {a}",
    "lower case": "password: # of: the app\n{c}\n  {a}",
    "quoted": "DB_PASS:\n{c}\n  \"{a}\"",
    "after": "DB_PASS:\n{c}\n  {a}\n  {c}\n{c}",
    "after a quote": "DB_PASS:\n{c}\n  \"b\n  {a}\"\n  {c}",
    "item": "- DB_PASS:\n{c}\n    {a}",
    "hash in a word": "DB_PASS:\n{c}\n  b#{a}",
    "hash in quotes": "DB_PASS:\n{c}\n  \"b\n  # {a}\n  b\"",
    "hash in single quotes": "DB_PASS:\n{c}\n  'b\n  #{a}\n  b'",
    "hash at the left in quotes": "DB_PASS:\n{c}\n  \"b\n# {a}\n  {a}\"",
    "hash in a block": "DB_PASS: |\n  # {a}\n  {a}\n{c}",
    "hash in a block below": "DB_PASS:\n{c}\n  |-\n  # {a}\n  {a}",
    "record": "- name: DB_PASS\n{c}\n  value: {a}",
    "record backwards": "- value: {a}\n{c}\n  name: DB_PASS",
    "nested record": "env:\n  - name: DB_PASS\n{c}\n        {c}\n    value: # of: the app\n{c}\n      {a}\n      {c}",
    "record with a block": "- name: DB_PASS\n  value: |\n    # {a}\n    {a}\n  {c}\n    {c}",
    "record with a block below": "- name: DB_PASS\n  value:\n{c}\n    |-\n    # {a}\n    {a}",
    "record with quotes": "- name: DB_PASS\n{c}\n  value: \"b\n    # {a}\n    b\"",
    "flow": "env: [{{\"name\": \"DB_PASS\", {c}\n{c}\n  \"value\": \"{a}\"}}]",
    "flow backwards": "env: [{{\"value\": \"{a}\", {c}\n  \"name\": \"DB_PASS\"}}]",
    "json": "env: {{\"password\": # of: the app\n{c}\n  \"{a}\", \"zone\": \"b\"}}",
    "json number": "env: {{\"size\": 1, \"DB_PASS\":\n{c}\n  {a}}}",
    "json of several lines": "env: {{password:\n{c}\n  \"b\n  # {a}\n  {a}\"\n  {c}\n  }}",
    "stray apostrophe": "note: |\n  'tis\nenv: [{{\"name\": \"DB_PASS\", # the apps' {{x}}\n{c}\n  \"value\": \"{a}\"}}]",
    "stray quote": "note: |\n  \"oops\nenv: [{{'name': 'DB_PASS', # the 5\" {{x}}\n{c}\n  'value': '{a}'}}]",
    "flag": "cmd:\n  - \"--password\" {c}\n{c}\n\n  - \"{a}\"",
}
# A # in a JSON string starts no comment. {n} is such a note, and the next record starts at the end of a line.
_QUOTED_HASH = {
    "note": '[{{"name":"DB_PASS","note":{n},"value":"{a}"}}, {{\n  "name":"PORT","value":"{port}"}}]',
    "note and port first": '[{{"value":"{port}","name":"PORT","note":{n}}}, {{\n  "name":"DB_PASS","value":"{a}"}}]',
    "value first": '[{{"value":"{a}","note":{n},"name":"DB_PASS"}}, {{\n  "value":"{port}","name":"PORT"}}]',
    "numbers": '[{{"name":"DB_PASS","note":{n},"value":{a}}}, {{\n  "name":"PORT","value":{port}}}]',
    "key": '[{{"name":"DB_PASS","a # b":{n},"value":"{a}"}}, {{\n  "name":"PORT","value":"{port}"}}]',
    "more lines": '[{{"name":"DB_PASS",\n  "note":{n},\n  "value":"{a}"}}, {{\n  "name":"PORT",\n  "value":"{port}"}}]',
    "list below": '[{{"note":{n},"ports":[\n  "{port}"]}}, {{"DB_PASS":"{a}"}}]',
    "elements": '[{n},\n  "{port}", "--password", "{a}"]',
}
_HASH_NOTES = [
    '"a # word"', '"# word"', '"a # {x} }, {"', r'"a \"b\" # word"', r'"a # b\\"', '"it\'s # x"', r'"a\n# word"',
    '"x, password: # y"', r'"run \"--password\" # b"',
]
# One value below its own name.
_BELOW = {
    "plain": "DB_PASS:\n  {a}",
    "quoted": "\"DB_PASS\":\n  \"{a}\"",
    "single quotes": "DB_PASS:\n  '{a}'",
    "deeper": "app:\n  db:\n    DB_PASS:\n      {a}",
    "comments": "DB_PASS: # of: the app\n\n  # rotates: weekly\n  {a} # old: x",
    "several lines": "DB_PASS:\n  correct horse {a}\n  {a}",
    "colon": "DB_PASS:\n  a:b:{a}",
    "quoted colon": "DB_PASS:\n  \"a: {a}\"",
    "block": "DB_PASS:\n  |-\n  {a}",
}
_KEPT_BELOW = {
    "map": "DB_PASS:\n  secretKeyRef:\n    name: db\n    key: 8081",
    "quoted map": "DB_PASS:\n  \"my key\": 8081",
    "list": "imagePullSecrets:\n  - name: registry\n  - name: other",
    "flow": "DB_PASS:\n  {name: x}",
    "empty": "DB_PASS:\nport: 8081",
    "null": "DB_PASS:\n  null\nport: 8081",
    "no secret": "db_pass_length:\n  16",
    "test result": "PASS:\n  12 checks",
    "error code": "ExpiredToken:\n  sign in again",
}


def _native(tool, text, sign):
    """Print a string as the tool does. "~" changes the password, the port and nothing else."""
    def fill(a, port):
        return text.replace("{a}", a).replace("{port}", port).split("\n")

    old, new = fill("739215", "8080"), fill("739216", "8081")
    if sign == "~":
        pairs = [[f"  {a}"] if a == b else [f"- {a}", f"+ {b}"] for a, b in zip(old, new, strict=True)]
    else:
        pairs = [[f"  {line}"] for line in new]
    lines = "\n".join(f"          {line}" for pair in pairs for line in pair)
    plan = _plan(f"      {sign} config = <<-EOT\n{lines}\n        EOT\n      ~ size = 1 -> 2")
    return plan.replace("Terraform", "OpenTofu") if tool == "tofu" else plan


@pytest.mark.parametrize("tool", ["terraform", "tofu"])
@pytest.mark.parametrize("sign", ["~", "+", " "])
@pytest.mark.parametrize("text", [
    *(record.format(note=note, a="{a}", port="{port}") for record in _NOTED.values() for note in (
        "Default value: 3 retries", "a - value: 3 b", "name: 4, key: 5", "use {env} or }", "w " * 300, "value: *** x value: 3")),
    *(f"{part}\n{other}" for below in _BELOW.values() for part, other in ((below, "port: {port}"), ("port: {port}", below))),
])
def test_a_password_in_yaml_of_a_plan_is_hidden_and_the_port_is_kept(text, sign, tool):
    plan = _native(tool, text, sign)
    stored = checkpoint_plan(plan)
    shown = [redact_plan_text(plan), redact_output_text(plan), _plan_block(plan, title="Plan", full_plan="")]
    for part in (*shown, parse_plan_details(plan), stored, stored_checkpoint_row(stored)):
        assert "73921" not in str(part)
    for part in shown:
        assert "8081" in part and ("8080" in part) == (sign == "~")
    assert shown[0].count("\n") == plan.count("\n") and redact_plan_text(shown[0]) == shown[0]


@pytest.mark.parametrize("tool", ["terraform", "tofu"])
@pytest.mark.parametrize("sign", ["~", "+"])
@pytest.mark.parametrize("comment", ["# rotate weekly", "# use {{x}} or don't: \"y", "#rotate"])
@pytest.mark.parametrize("port_first", [False, True])
@pytest.mark.parametrize("text", _COMMENTED.values(), ids=_COMMENTED)
def test_a_comment_does_not_end_a_password_and_is_kept(text, port_first, comment, sign, tool):
    port = "- port: {port}" if text.startswith("- ") else "port: {port}"
    comment = comment.replace("{{", "{").replace("}}", "}")
    body = text.format(c=comment, a="{a}")
    body = f"{port}\n{body}" if port_first else f"{body}\n{port}"
    plan = _native(tool, body, sign)
    stored = checkpoint_plan(plan)
    views = [
        redact_plan_text(plan), redact_output_text(plan), _plan_block(plan, title="Plan", full_plan=""),
        stored["plan_diff"], stored_checkpoint_row(stored)["plan_diff"], stored_checkpoint_row({"plan_show_text": plan})["plan_diff"],
    ]
    for shown in views:
        assert "73921" not in shown and "8081" in shown and ("8080" in shown) == (sign == "~")
        assert shown.count(comment) == plan.count(comment)
    failure = parse_failure_details(f"Error: refused\n\nProvider said:\n{body.replace('{a}', _CODE)}")
    assert "73921" not in str(parse_plan_details(plan)) and _CODE not in str(failure)
    assert views[0].count("\n") == plan.count("\n") and redact_plan_text(views[0]) == views[0]

    lines = body.replace("{a}", _CODE).replace("{port}", "8081").split("\n")
    for start in (7, 98):
        numbered = "\n".join(f"{number:3}   {line}" for number, line in enumerate(lines, start))
        shown = redact_output_text(numbered)
        assert _CODE not in shown and "8081" in shown and shown.count(comment) == numbered.count(comment)
        assert all(line.startswith(f"{number:3}") for number, line in enumerate(shown.split("\n"), start))


@pytest.mark.parametrize("tool", ["terraform", "tofu"])
@pytest.mark.parametrize("sign", ["~", "+"])
@pytest.mark.parametrize("comment", ["", "# use {x} or don't: \"y"])
@pytest.mark.parametrize("escaped", [False, True])
@pytest.mark.parametrize("note", _HASH_NOTES)
@pytest.mark.parametrize("text", _QUOTED_HASH.values(), ids=_QUOTED_HASH)
def test_a_hash_in_a_json_string_is_no_comment_and_keeps_the_next_record(text, note, escaped, comment, sign, tool):
    body = text.format(n=note, a="{a}", port="{port}")
    json.loads(body.replace("{a}", _CODE).replace("{port}", "8081"))
    if comment:
        # A real comment after the string, on the same line and on a line of its own.
        body = "env: " + body.replace("\n", f" {comment}\n{comment}\n") + f" {comment}"
    if escaped:
        body = f"env = {json.dumps(body)}"
    plan = _native(tool, body, sign)
    stored = checkpoint_plan(plan)
    views = [
        redact_plan_text(plan), redact_output_text(plan), _plan_block(plan, title="Plan", full_plan=""),
        stored["plan_diff"], stored_checkpoint_row(stored)["plan_diff"], stored_checkpoint_row({"plan_show_text": plan})["plan_diff"],
    ]
    for shown in views:
        assert "73921" not in shown and "8081" in shown and ("8080" in shown) == (sign == "~")
    assert "73921" not in str(parse_plan_details(plan))
    assert views[0].count("\n") == plan.count("\n") and redact_plan_text(views[0]) == views[0]

    lines = body.replace("{a}", _CODE).replace("{port}", "8081").split("\n")
    for start in (7, 98):
        shown = redact_output_text("\n".join(f"{number:3}   {line}" for number, line in enumerate(lines, start)))
        assert _CODE not in shown and "8081" in shown


@pytest.mark.parametrize("text", [
    f"password: ##{_CODE}", f"DB_PASS: #{_CODE}", f'# - "--password"\n# - "{_CODE}"', f'# - name: "DB_PASS"\n#   value: "{_CODE}"',
])
def test_a_secret_after_a_hash_or_in_a_comment_is_hidden(text):
    assert _CODE not in redact_output_text(text) and _CODE not in redact_plan_text(text)


@pytest.mark.parametrize("text", [
    "DB_PASS:\n# c\nport: 8081", "DB_PASS:\n# c\n  ref:\n    port: 8081", "port:\n# c\n  8081",
    "- name: DB_PASS\n# c\n- name: PORT\n  value: 8081", "name: DB_PASS\n---\n# c\nvalue: 8081",
    "cmd:\n  - \"--password\"\n    # (1 unchanged element hidden)\n  - \"8081\"",
])
def test_a_comment_does_not_join_a_secret_name_to_another_value(text):
    assert redact_output_text(text) == redact_plan_text(text) == text


@pytest.mark.parametrize("text", _KEPT_BELOW.values(), ids=_KEPT_BELOW)
def test_what_is_no_value_below_a_secret_name_is_kept(text):
    assert redact_output_text(text) == redact_plan_text(text) == text


@pytest.mark.parametrize("below", _BELOW.values(), ids=_BELOW)
def test_a_password_below_its_name_is_hidden_in_an_escaped_string_and_a_numbered_scan(below):
    text = f"{below.format(a=_CODE)}\nport: 8081"
    numbered = "\n".join(f"{number:3}   {line}" for number, line in enumerate(text.split("\n"), 7))
    for shown in (redact_output_text(json.dumps(text)), redact_output_text(numbered)):
        assert _CODE not in shown and "port: 8081" in shown
    assert all(f"{number:3}   " in redact_output_text(numbered) for number in range(7, 8 + text.count("\n")))


@pytest.mark.parametrize("piece", [
    '{"name": "DB_PASS", "note": "value: 3", "value": "x"}, ', '"value: 3", ', "'value: 3', ", 'a: "name: 4", ', "DB_PASS:\n", "DB_PASS:\n\n  # x\n",
    "DB_PASS:\n# c\n  \"x\n", '{"password":\n# c\n  "x\n', '# {"password":\n', '{"password": # ', "- name: DB_PASS\n# c\n  value:\n# d\n    x\n", "# \\", "  7   \n",
    '"note": "a # b", ', '"a # b', ", 'a # b", ': "\\" # ', r', \"a # b', r"\n# ", ", # ", ": \\\\\\\" # ", "['' # ",
])
def test_many_notes_and_names_take_linear_time(piece):
    text = '{"name": "DB_PASS", ' + piece * (200_000 // len(piece))
    started = time.monotonic()
    redact_output_text(text)
    assert time.monotonic() - started < 10


def test_many_yaml_entries_are_read_in_a_short_time():
    text = "\n".join(_entry('"DB_PASS"' if at % 2 else '"PORT"', f' "{at}"', at % 3) for at in range(20_000))
    started = time.monotonic()
    shown = redact_output_text(text)
    assert time.monotonic() - started < 10
    assert shown.count('"***"') == 10_000 and 'value: "19998"' in shown


@pytest.mark.parametrize("number", ["{:3}   ", "{}   ", "{:4}: ", "{} | ", "{:3} │ "])
def test_a_numbered_scan_keeps_its_line_numbers_beside_a_number_in_yaml(number):
    """The lines go from 9 to 10 inside the value, and one of them is empty."""
    code = ["- name: DB_PASS", "  value: |-", "    a", "", "    739215", "- name: SIZE", "  value: |-", "    888"]
    hidden = [*code[:2], "    ***", "", "    ***", *code[5:]]
    text, expected = ("\n".join(f"{number.format(at)}{line}".rstrip() for at, line in enumerate(lines, 7)) for lines in (code, hidden))
    assert redact_output_text(text) == expected


@pytest.mark.parametrize(("diff", "expected"), [
    (f"    - name: DB_PASS\n-     value: {_OLD}\n+     value: {_NEW}\n    - name: SIZE\n-     value: 5\n+     value: 6\n",
     "    - name: DB_PASS\n-     value: ***\n+     value: ***\n    - name: SIZE\n-     value: 5\n+     value: 6\n"),
    (f"-   - value: {_OLD}\n+   - value: {_NEW}\n      name: DB_PASS\n+   - name: SIZE\n+     value: 6\n",
     "-   - value: ***\n+   - value: ***\n      name: DB_PASS\n+   - name: SIZE\n+     value: 6\n"),
    (f"-   - name: DB_PASS\n+   - name: DB_NAME\n      value: {_OLD}\n",
     "-   - name: DB_PASS\n+   - name: DB_NAME\n      value: ***\n"),
])
def test_changed_lines_of_an_environment_entry_in_yaml(diff, expected):
    assert redact_plan_text(diff) == redact_output_text(diff) == expected


# The code of each line is two columns to the right of its change marker. {a} and {b} are the old and the new password.
_MIXED = {
    "map": "  name: DB_PASS\n- value: {a}\n+ value: {b}\n  port: 8081",
    "quoted map": "  \"name\": 'DB_PASS'\n  env: prod\n- \"value\": '{a}'\n+ \"value\": '{b}'\n  port: 8081",
    "value first": "- value: \"{a}\"\n+ value: \"{b}\"\n  name: DB_PASS\n- port: 8080\n+ port: 8081",
    "another field changed": "  name: DB_PASS\n- id: 1\n+ id: 2\n  value: {b}\n  port: 8081",
    "list": "  - name: PORT\n-   value: 8080\n+   value: 8081\n  - value:\n      {b}\n    name: DB_PASS\n  - name: ZONE\n    value: 8443",
    "a password becomes a port": "- - name: DB_PASS\n-   value:\n+ - value: |-\n-       {a}\n+       8081\n+   name: PORT",
    "a port becomes a password": "- - name: PORT\n-   value: 8081\n+ - name: DB_PASS\n+   value: {b}\n    id: 7",
    "renamed": "- name: PORT\n+ name: DB_PASS\n  value: {b}\n  port: 8081",
    "own name": "  password:\n-   {a}\n+   {b}\n- port: 8080\n+ port: 8081",
    "own name of a block": "- note: |\n+ DB_PASS: |\n    {b}\n  port: 8081",
    "json": "  {{\n    \"name\": \"DB_PASS\",\n-   \"value\": \"{a}\"\n+   \"value\": \"{b}\"\n  }}\n  port: 8081",
    "flag": "  - \"--password\"\n- - \"{a}\"\n+ - \"{b}\"\n  - \"8081\"",
    "flag becomes another": "- - \"--password\"\n+ - \"--size\"\n  - \"{a}\"\n  - \"8081\"",
    "documents": "  name: DB_PASS\n- value: {a}\n+ value: {b}\n  ---\n  name: PORT\n- value: 8080\n+ value: 8081",
}


@pytest.mark.parametrize("note", ["", " # forces replacement"])
@pytest.mark.parametrize("diff", _MIXED.values(), ids=_MIXED)
def test_each_side_of_a_changed_string_is_read_alone(diff, note):
    def body(old, new):
        lines = "\n".join(f"          {line}" for line in diff.format(a=old, b=new).split("\n"))
        return f"      ~ config = <<-EOT{note}\n{lines}\n        EOT\n      ~ size = 1 -> 2"

    plan, expected = _plan(body("739215", "739216")), _plan(body("***", "***"))
    expected = expected.replace("DB_PASS: |", "DB_PASS: ***")  # the mark of a block is hidden with its lines
    stored = checkpoint_plan(plan)
    for shown in (redact_plan_text(plan), redact_output_text(plan)):
        # Which quotes stand around the mark is not the point here.
        assert re.sub(r"[\"']?\*{3}[\"']?", "***", shown) == re.sub(r"[\"']?\*{3}[\"']?", "***", expected)
        assert redact_plan_text(shown) == shown
    for shown in (stored, stored_checkpoint_row(stored), _plan_block(plan, title="Plan", full_plan="")):
        assert "73921" not in str(shown) and "8081" in str(shown)
        assert ("8080" in str(shown)) == ("8080" in diff)
    failure = parse_failure_details(f"Error: refused\n\nsent\n{body('739215', '739216')}")
    assert "73921" not in str(failure) and "8081" in str(failure)
    assert _fields(body("739215", "739216"))[-1] == ("update", "1", "2")


@pytest.mark.parametrize("sign", ["+", "-"])
def test_a_changed_string_keeps_its_lines_when_a_rule_joins_them(sign):
    lines = ["-----BEGIN PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----", "739215", "-----END PRIVATE KEY-----",
             "739215", "-----END PRIVATE KEY-----", "Bearer", "739215", "password:", "Basic", "739215"]
    text = "      ~ config = <<-EOT\n" + "".join(f"          {sign} {line}\n" for line in lines) + "        EOT\n      ~ size = 1 -> 2"
    shown = redact_plan_text(text)
    assert "739215" not in shown and shown.count("\n") == text.count("\n") and shown.endswith("      ~ size = 1 -> 2")


@pytest.mark.parametrize("quote", ["", '"'])
def test_a_yaml_document_keeps_its_own_values(quote):
    text = "\n---\n".join(
        f"name: {quote}{name}{quote}\nvalue: {value}" if first else f"value: {value}\nname: {quote}{name}{quote}"
        for name, value, first in (("PORT", 8081, False), ("DB_PASS", _CODE, True), ("ZONE", 8082, False), ("SIZE", 8083, True))
    )
    expected = text.replace(_CODE, "***")
    assert redact_output_text(text) == redact_plan_text(text) == expected
    assert redact_output_text(json.dumps(text)) == json.dumps(expected)
    assert all(port in str(parse_failure_details(f"Error: refused\n\n{text}")) for port in ("8081", "8082", "8083"))


def test_dashes_in_a_block_do_not_end_a_record():
    text = f'- name: "DB_PASS"\n  note: |-\n    a\n    ---\n    b\n  value: "{_CODE}"'
    assert redact_output_text(text) == redact_plan_text(text) == text.replace(_CODE, "***")


@pytest.mark.parametrize("number", ["{:3}   ", "{}   ", "{:4}: ", "{} | ", "{:3} │ "])
@pytest.mark.parametrize("start", [5, 7, 8, 9, 97])
@pytest.mark.parametrize("name_first", [True, False])
def test_a_numbered_scan_keeps_the_line_number_of_a_value_below_its_name(number, start, name_first):
    lines = "\n".join([_entry('"PORT"', " 8081", name_first), _entry('"DB_PASS"', f"\n    {_CODE}", name_first)]).split("\n")
    text = "\n".join(f"{number.format(at)}{line}" for at, line in enumerate(lines, start))
    assert redact_output_text(text) == text.replace(_CODE, "***")


@pytest.mark.parametrize("text", [
    "- name: COUNT\n  value: 258\n- 'value': '739215'\n  'name': 'DB_PASS'\n- name: SIZE\n  value: 384",
    '- value: 258\n  name: COUNT\n- env: prod\n  name: "DB_PASS"\n  value: 739215\n- env: prod\n  name: SIZE\n  value: 384',
    '- env: prod\n  value: 739215\n  name: "DB_PASS"\n- env: prod\n  name: SIZE\n  value: 384\n- id: 258',
])
def test_an_error_of_one_line_hides_only_the_value_of_the_secret(text):
    details = str(parse_failure_details(f"Error: refused\n\n{text}"))
    assert _CODE not in details and "***" in details and "258" in details and "384" in details


@pytest.mark.parametrize("lines", [
    ('name  = "DB_PASS"', f'value = "{_OLD}" -> "{_NEW}"'),
    (f'value = "{_OLD}" -> "{_NEW}"', 'name  = "DB_PASS"'),
])
def test_an_environment_entry_on_several_plan_lines(lines):
    body = (
        "      ~ env = jsonencode(\n          ~ [\n              ~ {\n"
        + "".join(f"                  {'~' if '->' in line else ' '} {line}\n" for line in lines)
        + '                },\n              ~ {\n                    name  = "SIZE"\n'
        '                  ~ value = "5" -> "6"\n                },\n            ]\n        )'
    )
    assert _fields(body) == [("update", "***", None), ("update", '"5"', '"6"')]


def test_a_plan_in_a_pull_request_comment_hides_neighbor_secrets():
    shown = _plan_block(_plan(
        f'      ~ args = [\n          + "--password",\n          + "{_NEW}",\n          + "last",\n        ]\n'
        f'      ~ env = {json.dumps(_RECORD % _NEW)} -> "DB_PASS=a,{_NEW} DB_PWD={_NEW} size=5"'
    ), title="Plan", full_plan="")
    _check_hidden(shown)
    assert '+ "last"' in shown.replace("+           ", "") and "size=5" in shown


def test_an_open_quote_or_label_in_scan_output_keeps_the_next_lines():
    rest = "  main.tf:3-5\n  see http://localhost:8080,\n  size = 5\n"
    assert redact_output_text(f"Secret:\n{rest}") == f"Secret:\n{rest}"
    for start in ('password = "', "DB_PASS='", 'run --password "', '\\"DB_PASS\\":\\"'):
        safe = redact_output_text(f"{start}{_NEW} {_NEW}\n{rest}")
        _check_hidden(safe, case=start)
        assert safe.endswith(f"\n{rest}")


@pytest.mark.parametrize("start", ["PASS: ", "token_ttl: ", "run --secret-arn "])
def test_a_harmless_name_does_not_cover_for_the_secret_after_it(start):
    text = f"{start}DB_PASS={_NEW}"
    _check_hidden(redact_output_text(text), redact_plan_text(text), redact_and_bound_terminal_evidence(text))


@_each_text
@pytest.mark.parametrize("mark", ["", "..."])
def test_a_named_secret_that_lost_its_end_is_hidden(text, mark):
    for stop in range(text.index("newer") + 5, len(text)):
        _check_hidden(redact_and_bound_terminal_evidence(text[:stop] + mark), case=stop)


@pytest.mark.parametrize("text", [
    "status PASS",
    "status = PASS",
    '{"status": "PASS"}',
    "--- PASS: TestNetwork (0.01s)",
    "PASS: 12 checks",
    "bypass=true compass=north",
    "pass_through=on pass_count=3 passRate=9",
    "not authorized to perform: iam:PassRole on resource x",
    "webhook: connection refused",
    "webhook_timeout=30",
    "GET https://hooks.slack.com/ failed",
    "see https://discord.com/developers/docs",
    "flags \"--password\", \"--user\" are required",
    "run --secret-arn arn:x --verbose",
    "PWD=/work OLDPWD=/home",
    "PWD: /work",
    "run --pwd /work",
    "cd $PWD, then run",
    "cd /work; PWD=/work; ls",
    "UID=1000; HOST=x; PWD=/work; OLDPWD=/home; ls",
    "PWD=$HOME; USER=app; ls",
    "Server=db;Database=x PWD=/work ls",
    "Server=db;Uid=app;Trusted_Connection=yes",
    "name: app\nvalue: 5",
    "metadata:\n  name: db-password\nspec:\n- value: 5",
    '{"name":"SECRET_ARN","value":"arn:x"}',
    '{"name":"DB_PASS"},{"name":"SIZE","value":"5"}',
    '{"name":"DB_PASS","value":""}',
    '{"name":"DB_PASS","value":null}',
    '{"name":"Hide the secret here","value":"5"}',
    '"--password",\n"--user",\n"bob"',
    '"--password",\n# (1 unchanged element hidden)\n"bob"',
    '"--secret-arn",\n"arn:x"',
])
def test_ordinary_text_is_kept(text):
    assert redact_output_text(text) == text
    assert redact_plan_text(f"{text}\n") == f"{text}\n"


@pytest.mark.parametrize("name", ["pass_through", "iam_pass_role", "bypass", "db_pass_length", "webhook_timeout",
                                  "PWD", "OLDPWD", "pwd", "db_pwd_length"])
def test_a_name_that_holds_no_secret_is_not_one(name):
    assert not names_a_secret(name)


def test_notes_after_wide_padding_are_still_read():
    pad = " " * 40
    text = _plan(
        f'      ~ ami = "a" -> "b"{pad}# forces replacement\n'
        f'      ~ zone = "a" -> "b"{pad}# forces something else\n      ~ tag = "a" -> "b"{pad}# whitespace changes'
    )
    [change] = parse_plan_details(text).changes or []
    assert change["fields"] == [
        {"path": "ami", "change": "update", "before": '"a"', "after": '"b"', "forces_replacement": True},
        {"path": "tag", "change": "update", "before": '"a"', "after": '"b"'},
    ]
    assert change["fields_omitted"] == 1


@pytest.mark.parametrize("line", [
    "      ~ size = 1{pad}x", "      ~ size{pad}x", "{pad}x", "      ~ password = 1{pad}x", "      ~ size = [{pad}x",
    "      ~ size = 1{pad}# forces x", "      ~ x = \"--password{pad}-x\"", "      }}{pad}x",
])
def test_padded_lines_take_linear_time(line):
    text = _plan(line.format(pad=" " * 200_000))
    started = time.process_time()
    redact_plan_text(text)
    parse_plan_details(text)
    assert time.process_time() - started < 2


def test_an_open_quote_in_a_plan_value_takes_linear_time():
    started = time.process_time()
    [change] = parse_plan_details(_plan('      ~ size = "' + '\\"' * 50_000)).changes or []
    assert time.process_time() - started < 2
    assert (change["fields"], change["fields_omitted"]) == ([], 1)


@pytest.mark.parametrize("piece", ['--password "', "--password \\\"", "--password ", "--password\", ", "DB_PASS", "pass_",
                                   "https://hooks.slack.com/services/", 'DB_PASS="\\"', 'DB_PASS=\\\\"',
                                   '"--password",\n', '"--password", ', '"name":"DB_PASS",', '"value":"', '"value":"5",',
                                   '"name":"DB_PASS","value":"5",', 'value=\\\\" name=\\"', 'value="\\"', "DB_PASS=a,",
                                   "password=,", "a,", "name ", "DB_PWD", " - ", "Server=db;Pwd=", "Pwd=", "Server=", "pwd=a ", ";", "Server=db;Pwd='",
                                   "- name: DB_PASS\n", "- name: DB_PASS\n  value: |\n", " value:\n", "- ", "  ",
                                   '"--password", "a\n', "--password 'a\n", 'DB_PASS="\n', "DB_PASS=a, ", 'DB_PASS=a"',
                                   'DB_PASS=a,"', 'DB_PASS=a, "', "password=\\", "\\", "a=b,", '"', "Server=a;Pwd=\\\\"])
def test_long_hostile_text_does_not_stall_the_redactor(piece):
    started = time.process_time()
    redact_output_text(piece * (60_000 // len(piece)))
    redact_plan_text(piece * (60_000 // len(piece)))
    assert time.process_time() - started < 5
