# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A secret is hidden up to its real end: a whole token, a whole quoted string and every line of a block.

A failed check names the case and never prints the text itself.
"""
from __future__ import annotations

import json
import time

import pytest

from src.core.terminal_evidence import redact_and_bound_terminal_evidence, redact_output_text, redact_text
from src.domain.engine.failure_details import parse_failure_details
from src.domain.engine.plan_details import parse_plan_details, redact_plan_text
from src.domain.engine.result import parse_result
from src.domain.formatters.artifacts import _cut_block, checkpoint_plan, folder_comment, stored_checkpoint_row
from src.domain.formatters.unmerged_apply import UnmergedApply
from tests.unit.test_failure_text_redaction import _comments
from tests.unit.test_outcome_evidence import _Folder
from src.platform.aws.run_registry import list_folder_records
from tests.unit.test_outcome_evidence import _RUN
from tests.unit.test_plan_summary import registry  # noqa: F401

_VALUE = "".join(("Qz7k", "W9pL", "3mTn", "V5xR"))
_TOKEN = "_".join(("github", "pat", "11FAKE" + _VALUE, _VALUE * 3))
_TOKENS = {
    "alone": f"the token {_TOKEN} was refused",
    "url": f"could not download git::https://{_TOKEN}@example.invalid/a/b.git?ref=v1",
    "url with a user": f"could not download https://x-access-token:{_TOKEN}@example.invalid/a/b.git",
    "encoded url": f"could not open https://example.invalid/?auth=user%3A{_TOKEN}",
    "encoded url of a classic token": f"could not open https://example.invalid/?auth=user%3A{'gh' + 'p_' + _VALUE * 2}",
    "query": f"could not open https://example.invalid/?a={_TOKEN}&size=5",
}
_ASSIGNMENTS = {
    f"{kind} {mark}": template.format(f"a{mark}{_VALUE}")
    for mark in ("&", ";", "]", "}", "&&", "];", ")", "#", "!", "$", ":", "|", "\\\\")
    for kind, template in {
        "list": '["DB_PASS={}", "SIZE=5"]', "single quotes": "['DB_PASS={}', 'SIZE=5']", "flag": '["--password={}", "SIZE=5"]',
        "escaped list": '[\\"DB_PASS={}\\", \\"SIZE=5\\"]', "bare": "DB_PASS={} SIZE=5", "colon": "password: {}\nSIZE=5",
        "export": "export 'DB_PASS={}' SIZE=5",
    }.items()
}
_ASSIGNMENTS |= {
    "like a label": f"DB_PASS=a&ab:{_VALUE} SIZE=5", "before a colon": f"DB_PASS=a;{_VALUE}: SIZE=5",
    "label in yaml": f"password: a;ab:{_VALUE}\nSIZE=5",
    "space": f'["DB_PASS=a {_VALUE}", "SIZE=5"]', "line break": f'["DB_PASS=a\\n{_VALUE}", "SIZE=5"]',
    **{f"{kind} holds{mark}": template.format(f"a{mark}{_VALUE}")
       for mark in (" x=", ";Server=", "; Database=", " --size ", "\\\\n x=")
       for kind, template in {
           "list": '["DB_PASS={}", "SIZE=5"]', "capital PASSWORD in a list": '["PASSWORD={}", "SIZE=5"]',
           "escaped list": '[\\"DB_PASS={}\\", \\"SIZE=5\\"]', "last in a list": '["SIZE=5", "DB_PASS={}"]',
           "single quotes": "export 'DB_PASS={}' SIZE=5", "container": 'run -e "DB_PASS={}" -e "SIZE=5"',
           "shell": 'export DB_PASS="{}" SIZE=5', "shell single quotes": "DB_PASS='{}' SIZE=5",
           "shell in a string": '"export DB_PASS=\\"{}\\" SIZE=5"', "password in a string": '"PASSWORD=\\"{}\\" SIZE=5"',
           "command in a list": '["sh", "-c", "DB_PASS=\\"{}\\" SIZE=5"]', "yaml list": '- "DB_PASS={}"\n- "SIZE=5"',
       }.items()},
    "quote": f'["DB_PASS=a\\"{_VALUE}", "SIZE=5"]', "like a field": f'["DB_PASS=a&{_VALUE}=x", "SIZE=5"]',
}
_BLOCKS = {
    "yaml": (f"password: |\n  {_VALUE}\n\n  {_VALUE}\nsize: 5", "password: ***\n  ***\n\n  ***\nsize: 5"),
    "yaml folded": (f"- token: >-\n    {_VALUE}\n  size: 5", "- token: ***\n    ***\n  size: 5"),
    "yaml json key": (f'"password": |\n  {_VALUE}\nsize: 5', '"password": ***\n  ***\nsize: 5'),
    "yaml scan": (f"   9   password: |\n  10     {_VALUE}\n  11   size: 5", "   9   password: ***\n  10     ***\n  11   size: 5"),
    "yaml scan not aligned": (f"9 password: |\n10   {_VALUE}\n11 size: 5", "9 password: ***\n10   ***\n11 size: 5"),
    **{f"yaml with a number {lead}": (f"{key}password: |\n      {lead} {_VALUE}\n  size: 5", f"{key}password: ***\n      ***\n  size: 5")
       for lead in ("2024", "12:", "7 |", "7 │") for key in ("  ", "- ")},
    **{f"yaml quoted keys {quote}{style}": (
        f"- {quote}name{quote}: {quote}DB_PASS{quote}\n  {quote}value{quote}: {style}\n    {_VALUE}\n\n      {_VALUE}\n"
        f"- {quote}name{quote}: {quote}SIZE{quote}\n  {quote}value{quote}: {quote}5{quote}",
        f"- {quote}name{quote}: {quote}DB_PASS{quote}\n  {quote}value{quote}: {style}\n    ***\n\n      ***\n"
        f"- {quote}name{quote}: {quote}SIZE{quote}\n  {quote}value{quote}: {quote}5{quote}")
       for quote in ("\"", "'") for style in ("|-", "|", ">", "|2-", ">+ # note")},
    "yaml quoted value of two lines": (f'- "name": "DB_PASS"\n  "value": "a\n    {_VALUE}"\nsize: 5', '- "name": "DB_PASS"\n  "value": "***"\n    ***\nsize: 5'),
    **{f"yaml PASS {style}": (f"PASS: {style}\n  {_VALUE}\n    {_VALUE}\nsize: 5", f"PASS: ***{style[len(mark):]}\n  ***\n    ***\nsize: 5")
       for style, mark in (("|-", "|-"), ("|", "|"), (">", ">"), ("|2-", "|2-"), ("|+ # note", "|+"))},
    **{f"heredoc before its name from line {first}{mark}": (
        f"{first}{mark}   value = <<-EOT\n{first + 1}{mark}     {_VALUE}\n{first + 2}{mark}   EOT\n{first + 3}{mark}   name = \"DB_PASS\"",
        f"{first}{mark}   value = <<-EOT\n{first + 1}{mark}     ***\n{first + 2}{mark}   EOT\n{first + 3}{mark}   name = \"DB_PASS\"")
       for first in (7, 8, 9, 97, 98, 99) for mark in ("", ":")},
    **{f"heredoc after its name from line {first}": (
        f"{first}   name = \"DB_PASS\"\n{first + 1}   value = <<-EOT\n{first + 2}     {_VALUE}\n{first + 3}   EOT\n{first + 4}   size = 5",
        f"{first}   name = \"DB_PASS\"\n{first + 1}   value = <<-EOT\n{first + 2}     ***\n{first + 3}   EOT\n{first + 4}   size = 5")
       for first in (8, 9, 98, 99)},
    **{f"yaml entry from line {first}": (
        f"{first} - name: DB_PASS\n{first + 1}   value: {_VALUE}\n{first + 2} - name: SIZE\n{first + 3}   value: 5",
        f"{first} - name: DB_PASS\n{first + 1}   value: ***\n{first + 2} - name: SIZE\n{first + 3}   value: 5") for first in (7, 8, 9, 99)},
    **{f"yaml quoted keys from line {first}": (
        f'{first} - "name": "DB_PASS"\n{first + 1}   "value": |-\n{first + 2}     {_VALUE}\n{first + 3} - "name": "SIZE"\n{first + 4}   "value": "5"',
        f'{first} - "name": "DB_PASS"\n{first + 1}   "value": |-\n{first + 2}     ***\n{first + 3} - "name": "SIZE"\n{first + 4}   "value": "5"')
       for first in (7, 8, 9, 98, 99)},
    "heredoc with a number": (f"  password = <<EOF\n    7 {_VALUE}\nEOF\nsize = 5", "  password = ***\n    ***\nEOF\nsize = 5"),
    "heredoc": (f"password = <<-EOT\n  {_VALUE}\n  EOT\nsize = 5", "password = ***\n  ***\n  EOT\nsize = 5"),
    "heredoc at the left": (f"  password = <<EOF\n{_VALUE}\n\n{_VALUE}\nEOF\n  size = 5", "  password = ***\n***\n\n***\nEOF\n  size = 5"),
    "heredoc in a shell": (f"DB_PASS=$(cat <<'EOF'\n{_VALUE}\nEOF\n)\nsize=5", "DB_PASS=*** <<'EOF'\n***\nEOF\n)\nsize=5"),
    "heredoc scan": (f"  12   password = <<-EOT\n  13     {_VALUE}\n  14   EOT\n  15   size = 5",
                     "  12   password = ***\n  13     ***\n  14   EOT\n  15   size = 5"),
    "heredoc scan with bars": (f"  12 ┌ password = <<-EOT\n  13 │   {_VALUE}\n  14 └ EOT\n\nsize = 5",
                               "  12 ┌ password = ***\n  13 │   ***\n  14 └ EOT\n\nsize = 5"),
    "heredoc scan without its end": (f"  12   password = <<-EOT\n  13     {_VALUE}\n\nsize = 5", "  12   password = ***\n  13     ***\n\nsize = 5"),
    "heredoc source lines": (f"   3:   password = <<-EOT\n   4:     {_VALUE}\n   5:   EOT\n   6:   size = 5",
                             "   3:   password = ***\n   4:     ***\n   5:   EOT\n   6:   size = 5"),
    "heredoc beside its name": (f'name = "DB_PASS"\nvalue = <<EOT\n{_VALUE}\nEOT\nsize = 5', 'name = "DB_PASS"\nvalue = <<EOT\n***\nEOT\nsize = 5'),
    "heredoc before its name": (f'value = <<EOT\n{_VALUE}\nEOT\nname = "DB_PASS"', 'value = <<EOT\n***\nEOT\nname = "DB_PASS"'),
}


def _check_hidden(*shown: object, case: object = "") -> None:
    text = " ".join(item if isinstance(item, str) else json.dumps(item) for item in shown)
    if any(_VALUE[start:start + 4] in text for start in range(0, len(_VALUE), 4)):
        pytest.fail(f"part of a secret is visible {case}", pytrace=False)


def _plan(body: str) -> str:
    return (
        "Terraform will perform the following actions:\n\n"
        f'  # a_b.c will be updated in-place\n  ~ resource "a_b" "c" {{\n{body}\n      ~ size = 1 -> 2\n    }}\n\n'
        '  # a_b.gone will be destroyed\n  - resource "a_b" "gone" {\n      - size = 5 -> null\n    }\n\n'
        "Plan: 0 to add, 1 to change, 1 to destroy.\n"
    )


def _check_plan(text: str) -> None:
    """The secret is gone, and the field and the deletion after it are still there."""
    inner = "\n".join(f"          {line}".rstrip() for line in text.split("\n"))
    for body in (f"      ~ script = <<-EOT\n{inner}\n        EOT", f'      ~ script = "old" -> {json.dumps(text)}'):
        plan = _plan(body)
        details = parse_plan_details(plan)
        stored = checkpoint_plan(plan)
        again = stored_checkpoint_row(stored)
        comment = folder_comment("infra/a", {"succeeded": True, "status": "succeeded", "account_id": "123456789012"}, {"tf/plan.out": plan}, action="plan")
        _check_hidden(redact_plan_text(plan), details.changes, stored, again, comment)
        assert "a_b.gone" in comment
        assert again["plan_diff"] == stored["plan_diff"]
        update, delete = details.changes or []
        assert update["fields"][-1] == {"path": "size", "change": "update", "before": "1", "after": "2"}  # type: ignore[index]
        assert (delete["address"], delete["action"]) == ("a_b.gone", "delete")


@pytest.mark.parametrize("text", [*_TOKENS.values(), *_ASSIGNMENTS.values()], ids=[*_TOKENS, *_ASSIGNMENTS])
def test_a_whole_value_is_hidden_and_the_next_field_is_kept(text):
    for shown in (redact_output_text(text), redact_plan_text(text), redact_and_bound_terminal_evidence(text)):
        _check_hidden(shown)
        assert ("SIZE=5" in text) == ("SIZE=5" in str(shown)) and ("example.invalid/" in text) == ("example.invalid/" in str(shown))
    _check_plan(text)
    _check_hidden(_cut_block("Security findings", f"   4   {text}"))


@pytest.mark.parametrize(("text", "expected"), _BLOCKS.values(), ids=_BLOCKS)
def test_every_line_of_a_block_is_hidden_and_no_line_after_it(text, expected):
    assert redact_output_text(text) == expected
    assert redact_output_text(expected) == expected
    _check_hidden(redact_plan_text(text), redact_and_bound_terminal_evidence(text), _cut_block("Security findings", text))
    _check_plan(text)
    error = f"Error: refused\n\n  on main.tf line 3:\n\nsent\n{text}\n\nError: another\n\n  on b.tf line 4:\n"
    details = parse_failure_details(error)
    _check_hidden(details)
    assert details is not None and (details["file"], details["line"], details["error_count"]) == ("main.tf", 3, 2)


@pytest.mark.parametrize("text", [text.replace("\n", "\r\n") for text, _ in _BLOCKS.values()], ids=_BLOCKS)
def test_a_block_with_windows_line_ends_is_hidden(text):
    _check_hidden(redact_output_text(text), redact_plan_text(text), redact_and_bound_terminal_evidence(text))
    _check_plan(text)


@pytest.mark.parametrize("text", [
    *(text for name, text in _TOKENS.items() if "classic" not in name), *(_ASSIGNMENTS[name] for name in ("list ;", "escaped list &", "bare ]", "flag &", "like a field")),
    *(text for text, _ in _BLOCKS.values()),
])
def test_no_cut_shows_part_of_a_value(text):
    # A limit before the redactor leaves the start, and the limit after it leaves no more than that.
    # Nothing can name the secret in a text that was cut before its name, so those cuts are left out.
    name_end = text.find("DB_PASS") + len("DB_PASS") if "value = <<" in text else 0
    for stop in range(max(text.index(_VALUE[:4]) + 4, name_end), len(text)):
        for mark in ("", "..."):
            _check_hidden(redact_and_bound_terminal_evidence(text[:stop] + mark), case=stop)
        _check_hidden(redact_output_text(text[:stop]), redact_plan_text(text[:stop]), case=stop)
    for pad in range(0, 260, 3):
        _check_hidden(redact_and_bound_terminal_evidence("x" * pad + "\n" + text), case=pad)


@pytest.mark.parametrize("scheme", ["Bearer", "Basic", "bearer"])
@pytest.mark.parametrize("value", [
    f'"{_VALUE}"', f"'{_VALUE}'", f'"ab {_VALUE} {_VALUE}"', f"'ab {_VALUE}'", f'\\"ab {_VALUE}\\"', f'"{_VALUE}', f"'ab {_VALUE}",
])
def test_a_quoted_bearer_or_basic_value_is_hidden_whole(scheme, value):
    for label in ("Authorization: ", "Authorization=", "token: "):
        text = f"Send {label}{scheme} {value}"
        ends = ("", " size=5") if value.endswith(('"', "'")) else ("",)
        for end in ends:
            title = UnmergedApply(1, 1, "open", title=text + end).registry_field(1)["title"]
            shown = (title, redact_text(text + end), redact_output_text(text + end), redact_plan_text(text + end),
                     redact_and_bound_terminal_evidence(text + end))
            _check_hidden(*shown)
            assert set(shown) == {f"Send {label}***{end}"}
    _check_plan(f"Send Authorization: {scheme} {value}")
    if scheme != "Basic":
        _check_hidden(redact_output_text(f"Send {scheme} {value}"), UnmergedApply(1, 1, "open", title=f"Send {scheme} {value}").registry_field(1))


@pytest.mark.parametrize("secret", _TOKENS.values(), ids=_TOKENS)
@pytest.mark.parametrize("own_error", [True, False])
def test_a_token_in_a_failed_module_download_is_hidden_everywhere(monkeypatch, registry, secret, own_error):  # noqa: F811
    output = f"Initializing modules...\n\nError: Failed to download module\n\n  on main.tf line 12:\n  12: module \"a\" {{\n\n{secret}\n"
    folder = _Folder(monkeypatch, registry, "plan", {"init.out": output})
    step = {"step_name": "step-0", "status": "failed", "exit_code": 1, "duration_seconds": 1.0, "output": output}
    done = {"trigger_id": folder.exec_id, "status": "failed", "steps": [step]} | ({"error": secret} if own_error else {})
    result = parse_result(done, folder.exec_id)
    summary, row = folder.collect(error=result.error)
    outcome = {"succeeded": False, "account_id": "123456789012", "failure_details": row["failure_details"], **row["outcome"]}
    comment = folder_comment("infra/a", outcome, {}, action="plan") + _comments("plan", row)
    _check_hidden(result.error, summary, row, list_folder_records(_RUN)[0], comment)
    details = row["failure_details"]
    assert (details["summary"], details["file"], details["line"]) == ("Failed to download module", "main.tf", 12)
    assert details["detail"].startswith(secret[:9]) and "Failed to download module" in comment


@pytest.mark.parametrize("end", ["password: |", "password: >-", "password = <<EOT", "DB_PASS=$(cat <<EOF"])
def test_a_plan_string_that_ends_in_a_block_opener_hides_nothing_after_it(end):
    for body in (f'      + cmd = "{end}"', f"      + cmd = <<-EOT\n          {end}\n        EOT"):
        update, delete = parse_plan_details(_plan(body)).changes or []
        assert [field["path"] for field in update["fields"]] == ["cmd", "size"]  # type: ignore[attr-defined]
        assert delete["address"] == "a_b.gone"
        assert '  - resource "a_b" "gone" {' in redact_plan_text(_plan(body))


def test_an_error_location_after_a_block_opener_is_kept():
    for opener in ("password: |", "password = <<EOT"):
        details = parse_failure_details(f"Error: invalid {opener}\n\n  on main.tf line 3, in x:\n\nFix the file.\n")
        assert details is not None
        assert (details["file"], details["line"], details["detail"]) == ("main.tf", 3, "Fix the file.")


@pytest.mark.parametrize(("text", "expected"), [
    ("GET https://h.invalid/x?password=ab&size=5&zone=b", "GET https://h.invalid/x?password=***&size=5&zone=b"),
    ("DB_PASS=x; ls", "DB_PASS=***; ls"),
    ("{DB_PASS=x}", "{DB_PASS=***}"),
    ("[password=x]: refused", "[password=***]: refused"),
    ("Password=ab;Data Source=db;Size=5", "Password=***;Data Source=db;Size=5"),
    ('"Password=ab;Server=db"', '"Password=***;Server=db"'),
    ('"--password=a;b --size 5"', '"--password=*** --size 5"'),
    ('{"command": "DB_PASS=a SIZE=5 run", "size": 5}', '{"command": "DB_PASS=*** SIZE=5 run", "size": 5}'),
    ('["sh", "-c", "DB_PASS=a SIZE=5 run"]', '["sh", "-c", "DB_PASS=*** SIZE=5 run"]'),
    ('{\n  "name": "DB_PASS",\n  "value": 7,\n  "size": 5\n}', '{\n  "name": "DB_PASS",\n  "value": "***",\n  "size": 5\n}'),
    ('{\n  "name": "DB_PASS",\n  "value": null,\n  "size": 5\n}',) * 2,
    ('{\n  "name": "SECRET_ARN",\n  "value": "arn:x",\n  "size": 5\n}',) * 2,
    ("status: PASS\nsize: 5",) * 2,
    ("PASS: 12 checks\n  size 5",) * 2,
    ("PASS: | a | b |\n  size 5",) * 2,
    ('Basic "authentication" is on',) * 2,
    ('"Authorization: Bearer " + name + " x"', '"Authorization: *** " + name + " x"'),
    ("Authorization: Bearer abc size=5", "Authorization: *** size=5"),
    ('"DB_PASS=a&b\\nSIZE=5"', '"DB_PASS=***\\nSIZE=5"'),
    ("github_pat_path is not set", "github_pat_path is not set"),
    ("git::ssh://git@github.com/a/b.git", "git::ssh://git@github.com/a/b.git"),
    ("cat <<EOF\nsize = 5\nEOF", "cat <<EOF\nsize = 5\nEOF"),
    ("script: |\n  size = 5\nport: 7", "script: |\n  size = 5\nport: 7"),
    ("| password | size |\n| x | 5 |", "| password | size |\n| x | 5 |"),
    ('name = "SIZE"\nvalue = <<EOT\n5\nEOT', 'name = "SIZE"\nvalue = <<EOT\n5\nEOT'),
])
def test_ordinary_text_around_a_value_is_kept(text, expected):
    for redact in (redact_output_text, redact_plan_text, redact_and_bound_terminal_evidence):
        assert redact(text) == expected


@pytest.mark.parametrize("piece", [
    '"DB_PASS=a&', '"DB_PASS=\\\\', '"DB_PASS=a\\n', '"DB_PASS=a ', "password=a;", "password=;", "password=a]a ", "password: |\n",
    "password: |\n  a\nE\n", "password = <<EOT\n", "password = <<E\nE2\n", "value = <<EOT\n", '  value = <<EOT\nname = "x"\nEOT\n',
    '["DB_PASS=a x=', '"DB_PASS=\\"a ', '"DB_PASS=\\"a\\" x=', "'DB_PASS=a x=", '-e "DB_PASS=a" ', "PASS: |\n", '- "name": "DB_PASS"\n',
    '"value": |\n', '- "name": "DB_PASS"\n  "value": |\n    a\n', "9 value = <<EOT\n10 a\n", 'Bearer "', 'Bearer "a ', "Bearer 'a ", 'Basic \\"a',
    '"a: |\\n', "password = a(", "github_pat_", "github_pat_A", "1 ",
])
def test_long_hostile_text_takes_linear_time(piece):
    text = piece * (60_000 // len(piece)) + "\nEOT"
    started = time.process_time()
    for redact in (redact_output_text, redact_plan_text, redact_and_bound_terminal_evidence):
        redact(text)
    assert time.process_time() - started < 5


@pytest.mark.parametrize("start", ['DB_PASS="', '"DB_PASS=', "password=", "password: "])
@pytest.mark.parametrize("fill", [" ", "\\", "\\n", ";", "& ", '\\"', "]a"])
def test_a_long_value_takes_linear_time(start, fill):
    text = start + fill * (60_000 // len(fill))
    started = time.process_time()
    for redact in (redact_output_text, redact_plan_text, redact_and_bound_terminal_evidence):
        redact(text)
    assert time.process_time() - started < 5
