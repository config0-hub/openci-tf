# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Uniform secret redaction and hard bounds for terminal evidence."""

from __future__ import annotations

import bisect
import json
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import islice
from typing import Final

MAX_TERMINAL_EVIDENCE_TEXT_CHARS: Final = 256
MAX_TERMINAL_EVIDENCE_TEXT_JSON_BYTES: Final = 260
MAX_TERMINAL_EVIDENCE_FIELDS: Final = 16
MAX_TERMINAL_EVIDENCE_ITEMS: Final = 16
MAX_TERMINAL_EVIDENCE_DEPTH: Final = 4
MAX_TERMINAL_EVIDENCE_KEY_CHARS: Final = 64

_REDACTED: Final = "***"
_TRUNCATED: Final = "..."
_MIN_INTEGER: Final = -(2**63)
_MAX_INTEGER: Final = 2**63 - 1
_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GITHUB_TOKEN_RE = re.compile(
    # An installation token is ghs_ and up to three dotted base64url parts.
    # github_pat_ is a fine-grained token. In a URL a token can stand right after an encoded character such as %3A.
    r"(?:\b|(?<=%[0-9A-F]{2}))(?:ghs_[A-Za-z0-9._-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}\b)"
    r"|github_pat_[A-Za-z0-9]{20,}[A-Za-z0-9_]*", re.IGNORECASE
)
# The start of one, left by an earlier limit. A name such as github_pat_path has no capital or digit.
_CUT_GITHUB_TOKEN_RE = re.compile(r"github_pat_(?=[a-z]*[A-Z0-9])[A-Za-z0-9]+(?:\.{3})?\Z")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)(\s+)[A-Za-z0-9._~+/=-]+")
# The length keeps prose such as "Basic authentication".
_BASIC_RE = re.compile(r"(?i)\b(Basic)(\s+)[A-Za-z0-9+/]{20,}=*")
# Bearer "x y". In "Bearer " + token the quote closes the string, and a space or a comma follows it.
_QUOTED_SCHEME_RE = re.compile(
    r"(?i:\b(?P<scheme>Bearer|Basic))[ \t]+(?=\\*[\"'][^\s,;:)\]}\\\"'])(?P<value>"
    r"(?P<quote>(?P<escape>\\+)\")(?:[^\"\\\r\n]|(?!(?P=quote))\\+[^\\\r\n])*(?:(?P=quote))?"
    r"|\"(?:[^\"\\\r\n]|\\.)*\"?|'(?:[^'\r\n]*'|[^'\"\r\n]*))"
)
_LONG_BASE64_RE = re.compile(r"[A-Za-z0-9+/]{20}")
_URI_CREDENTIAL_RE = re.compile(r"(?i)(https?://)(?:[^\s/@:]+):([^\s/@]+)@")
# The path of these addresses is the credential.
_WEBHOOK_URL_RE = re.compile(
    r"(https://(?:hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)"
    r"|(?:[\w-]{1,63}\.)?discord(?:app)?\.com/api/(?:v\d{1,3}/)?webhooks"
    r"|(?:[\w-]{1,63}\.)?webhook\.office\.com/webhookb2|outlook\.office(?:365)?\.com/webhook)/)"
    r"[^\s\"'\\<>`,:;)]+",
    re.IGNORECASE,
)
_PRIVATE_KEY_RE = re.compile(
    # Stopping at the next key keeps headers without an end from rescanning all the text.
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:(?!-----BEGIN ).)*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_WORD = r"[A-Za-z_][\w.-]{0,63}"
# A quote with more text right after it does not end a value: a"b but not a", b.
_INNER_QUOTE = r"\\{0,8}[\"'](?![\s,;:)\]}\\\"']|\.?\Z|\.\s)"
_INNER_COMMA = (
    # A comma belongs to an unquoted value unless a list of fields starts after it: a,size=5,zone=b or a,size: 5.
    rf",(?![\s\"'\\]|\Z|{_WORD}(?:=[^\s,=]{{0,256}},{_WORD}=|:\s))"
    # The same for a,"b" and a, "b", unless it is a,"size": 5.
    rf"|,[ \t]*(?={_INNER_QUOTE})(?!\\*[\"'][\w.-]{{1,64}}\\*[\"']\s*[:=])"
    rf"(?:\\*\"[^\"\r\n]*(?:\"|\Z)|'[^'\r\n]*(?:'|\Z)|{_INNER_QUOTE})"
)
# Only after an equals sign. After a colon the next words are usually a sentence.
_INNER_COMMA_AND_SPACE = rf",[ \t]+(?=[^\s,;&}}\]\"'\\])(?!{_WORD}(?:\s*=|:(?:\s|\Z))|--[a-z])"
_DATABASE_KEY = r"(?:server|data\ source|initial\ catalog|user\ id|database|driver|dsn)"
# The same for a;b, a&b, a]b and a}b, unless they end the value or a field starts after them: a&size=5.
_INNER_SEPARATOR = (
    r"[;&}\]]+(?![).:]*(?:[\s,;&}\]\"'\\]|\Z))"
    rf"(?!{_WORD}\s*=|\s?{_DATABASE_KEY}\s*=)"
)
# A backslash belongs to the value too, unless it writes a line break or a quote.
_INNER_BACKSLASH = r"\\+(?![\\nrt\"'\s]|\Z)"
# A comment after "password:" is not its value. On the same line "#x" can be one, and "# x" cannot.
_NO_COMMENT = (
    r"(?!(?:\s|\\{1,8}[nrt])+\#+(?:\s|\\{1,8}[nrt]|\Z)|(?:[ \t\r]|\\{1,8}[rt])*(?:\n|\\{1,8}n)(?:\s|\\{1,8}[nrt])*\#)"
)
# PASS counts only as a whole part of a name, such as DB_PASS or dbPass, and not in bypass or pass_through.
_PASS_PART = (
    r"(?:(?<![a-z])pass(?![a-z])|(?-i:(?<=[A-Za-z0-9])(?<![Bb]y)Pass(?![a-z])))"
    r"(?![_-]?(?:through|role|count|rate|fail))"
)
# DB_PWD, dbPwd and MYSQL_PWD. PWD and OLDPWD alone are the directories of the shell.
_PWD_PART = r"(?:(?<=[a-z0-9])|(?<=[a-z0-9][_-]))(?<!\bold)(?:pwd(?![a-z])|(?-i:Pwd(?![a-z])))"
_SECRET_WORDS = (
    r"(?:pass(?:word|wd|phrase)|secret|token|credential|authorization"
    rf"|(?:api|access|private)[_-]?key|connection[_-]?string|webhook[_-]?ur[il]|{_PASS_PART}|{_PWD_PART})"
)
_SECRET_LABEL_RE = re.compile(rf"{_SECRET_WORDS}[\w-]{{0,64}}(?:\\*[\"'])?\s*[=:]\s*(?:\\*[\"'])?\Z", re.IGNORECASE)
_SECRET_NAME_RE = re.compile(_SECRET_WORDS, re.IGNORECASE)
# A name such as token_ttl or secret_arn describes the secret and does not hold it.
_DESCRIBES_SECRET = (
    r"(?:[_-](?:arns?|names?|length|ttl|versions?|validity|expiration|enabled|required)|http[_-]tokens)"
)
_DESCRIBES_SECRET_RE = re.compile(rf"{_DESCRIBES_SECRET}$", re.IGNORECASE)
# AWS error codes such as ExpiredToken. They say what went wrong and hold no secret.
_ERROR_CODE = r"(?-i:(?:Expired|Invalid|Missing)[A-Za-z]*(?:Token|Credential|AccessKey)[A-Za-z]*\b)"
# A harmless name is refused here, before its value is read. That value can be another NAME=secret.
_NAME_START = rf"(?<![\w-])(?![\w-]*{_DESCRIBES_SECRET}(?![\w-]))"
_NAME = rf"[\w-]{{0,64}}?{_SECRET_WORDS}[\w-]{{0,64}}"
_YAML_BLOCK = r"[|>][-+\d]{0,2}"
# "PASS: 12 checks" is a test result, and "PASS: |-" at the end of a line opens a block.
_TEST_RESULT = rf"(?-i:PASS)\s*:(?![ \t]*{_YAML_BLOCK}(?:[ \t]+\#[^\r\n]*)?[ \t]*(?:[\r\n]|\Z))"
_NAME_AND_SEPARATOR = (
    rf"(?P<name>{_NAME_START}(?!{_ERROR_CODE}:\ |secretsmanager:\w|{_TEST_RESULT}){_NAME})"
    rf"(?P<separator>(?:\\*[\"'])?\s*(?:(?P<equals>=)|:){_NO_COMMENT}\s*)(?!{_ERROR_CODE})"
)
_LABELED_SECRET_RE = re.compile(
    r"(?ix)"
    r"(?P<prefix>(?!(?-i:PASS)\s*:)[\"']?\b(?:"
    r"aws_access_key_id|access_key_id|aws_secret_access_key|secret_access_key|"
    r"aws_session_token|session_token|authorization|client_secret|api_key|"
    r"db_password|master_password|secret_key|private_key|x-api-key|"
    r"password|passwd|secret|token"
    rf")\b[\"']?\s*[=:]{_NO_COMMENT}\s*)"
    # Another rule already hid this value. The quote after it closes the text around it.
    r"(?!\*{3}(?:[\s,;&}\]\"'\\]|\Z))"
    r"(?P<value>(?:Bearer|Basic)\s+(?:\*{3}|[A-Za-z0-9._~+/=-]+)|\"[^\"\r\n]*\"|'[^'\r\n]*'|"
    rf"(?:[^\s,;&}}\]]|{_INNER_COMMA}|{_INNER_SEPARATOR})+)"
)
# What can follow "--password" in a list without being its value. Anything else with a dash is a value.
_OTHER_FLAG = r"(?-i:--[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*|-[A-Za-z])"
_OTHER_FLAG_RE = re.compile(_OTHER_FLAG)
# --password x and, in a list, "--password", "x". Another flag is not a value.
_FLAG_AND_SEPARATOR = (
    rf"(?P<name>{_NAME_START}--{_NAME})"
    rf"(?P<separator>\s+(?!-)|\\*[\"']\s*,\s*(?=\\*[\"'])(?!\\*[\"']{_OTHER_FLAG}\\*[\"']))"
)
_QUOTED_VALUE = (
    # \"x\" ends at a quote with as many backslashes. A quote inside x has more, and one without any ends the text around it.
    r"(?P<escape>\\+)\"(?:[^\"\\]|(?!(?P=escape)\")\\+[^\\])*(?:(?P=escape)\"|\\*\Z)?"
    r"|\"(?:[^\"\\]|\\.)*\"|'[^']*'"
)
# Inside other text: DB_PASSWORD=x, "apiKey": "x" and \"token\":\"x\".
_NAMED_SECRET_RE = re.compile(
    rf"{_NAME_AND_SEPARATOR}(?P<value>{_QUOTED_VALUE}|(?:(?:Bearer|Basic)\s+)?"
    rf"(?!\\*[\"'])(?:[^\s,;&}}\]\"'\\]|{_INNER_QUOTE}|{_INNER_COMMA}|{_INNER_SEPARATOR}|{_INNER_BACKSLASH}"
    rf"|(?(equals){_INNER_COMMA_AND_SPACE}|(?!)))+)",
    re.IGNORECASE,
)
_SECRET_FLAG_RE = re.compile(
    rf"{_FLAG_AND_SEPARATOR}(?P<value>{_QUOTED_VALUE}|(?:[^\s\"'\\]|{_INNER_BACKSLASH})+)", re.IGNORECASE
)
# "DB_PASS=a;b" as one string. The quote before the name says where the string ends, whatever is in it.
_QUOTED_ASSIGNMENT_RE = re.compile(
    r"(?<![\w\\\"')\]}])(?P<open>(?P<escape>\\+)?(?P<quote>[\"']))"
    rf"(?P<name>(?:export\ )?{_NAME_START}{_NAME}[ \t]*=[ \t]*)"
    # A quote inside the value has more backslashes than the one that opened it.
    r"(?P<value>(?:(?(escape)"
    r"(?:(?!(?P=open))\\+[^\\\n]|[^\"\\\n])|(?:(?!(?P=quote))[^\\\n]|\\.)))+)",
    re.IGNORECASE,
)
# The string is one list element or one word of a shell, so all of it is the value.
_BEFORE_ELEMENT_RE = re.compile(
    r"(?:[\[,]|(?:\A|\n|\\n|[\"'])[ \t\d:|│]*[-+~]|(?<![\w-])(?:export|env|declare|-e|--env|--build-arg)[ \t=])(?:\s|\\+[nrt])*\Z"
)
_AFTER_ELEMENT_RE = re.compile(r"\\*[\"']\s*[,\]]")
# "sh", "-c", "DB_PASS=x ls": this element is a command.
_BEFORE_COMMAND_RE = re.compile(r"(?<![\w-])-[a-z]*c(?:\\*[\"'])?\s*,?(?:\s|\\+[nrt])*(?:[-+~][ \t]+)?\Z")
# The one value of a field, such as "command": "DB_PASS=x ls", is a command too.
_BEFORE_FIELD_VALUE_RE = re.compile(r"[=:(]\s*\Z")
_MAX_ELEMENT_LEAD: Final = 256


def _command_value_re(next_field: str) -> re.Pattern[str]:
    """Match a value at the start of a command. Its own quotes count before any field inside them."""
    return re.compile(
        r"(?:(?P<inner>\\*[\"'])(?:(?!(?P=inner))(?:\\+[^\\]|[^\\]))*(?P=inner)"
        # A run of backslashes is read at once, so a long one is not read again from each place in it.
        rf"|\A\\*[\"'].*|(?!{next_field})(?:\\*[\"']|\\+|[^\\]))+", re.IGNORECASE | re.DOTALL
    )


# Only a field that clearly starts after the value is kept: NAME= or --flag after a space, and ;Server=.
_NEXT_WORD = rf"(?:\s|\\{{1,8}}[nrt]){{1,8}}(?:(?:export\ )?{_WORD}=|--[a-z])"
_COMMAND_VALUE_RE = _command_value_re(_NEXT_WORD)
# Only these names stand in a database connection string.
_CONNECTION_NAME_RE = re.compile(r"(?:password|pwd)[ \t]*=[ \t]*", re.IGNORECASE)
_CONNECTION_VALUE_RE = _command_value_re(rf"(?:{_NEXT_WORD}|;\s?{_DATABASE_KEY}\s?=)")
_URI_PASSWORD_RE = re.compile(r"(\w://)(?:[^\s/@:\"]*):([^\s/@\"]+)@")
# Text that an earlier limit cut can hold the start of a secret without its end.
_CUT_VALUE = r"(?P<value>\"(?:[^\"\\]|\\.)*\\?|'[^']*)\Z"
_CUT_NAMED_SECRET_RE = re.compile(_NAME_AND_SEPARATOR + _CUT_VALUE, re.IGNORECASE | re.DOTALL)
_CUT_SECRET_FLAG_RE = re.compile(_FLAG_AND_SEPARATOR + _CUT_VALUE, re.IGNORECASE | re.DOTALL)
# Up to five digits at the very end are a port.
_CUT_URI_PASSWORD_RE = re.compile(r"(\w://)(?:[^\s/@:\"]*):((?!\d{1,5}\Z)[^\s/@\"]+)\Z")
# A header without key material after it is only a mention of the format.
_CUT_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?=(?:\s|\\+[nr])*(?:Proc-Type|[A-Za-z0-9+/=]{16}|[A-Za-z0-9+/=]+(?:\.\.\.)?\Z)).*\Z", re.DOTALL
)

_NAME_AND_SEPARATOR_RE = re.compile(_NAME_AND_SEPARATOR, re.IGNORECASE)
# {"name": "DB_PASS", "value": "x"} names the secret in the field beside it, in either order.
_RECORD_FIELD_RE = re.compile(r"(?<![\w-])(name|key|value)(?:\\*[\"'])?\s*[=:]\s*", re.IGNORECASE)
# The strings that are a value or an element, for each way to write their quotes. Inside "x" they are \"x\" and \\\"x\\\".
# A string before a colon is the name of a field.
_DOUBLE_QUOTED, _SINGLE_QUOTED = r"\"(?:[^\"\\\n]|\\.)*\"", r"'(?:[^'\n]|'')*'"
_STRING_RES: Final = tuple(
    re.compile(rf"(?P<lead>[=:,>\[(]\s*)(?P<string>{string})(?=[\s,;)\]}}\\\"']|$)(?!\s*[=:])", re.MULTILINE)
    for string in (
        f"{_DOUBLE_QUOTED}|{_SINGLE_QUOTED}", _DOUBLE_QUOTED, _SINGLE_QUOTED,
        *(rf"(?<!\\)\\{{{depth}}}\"(?:[^\"\\\n]|(?!\\{{{depth}}}\")\\+[^\\\n])*\\{{{depth}}}\"" for depth in (1, 3)),
    )
)
# The strings with one kind of quote.
_STRINGS_BY_QUOTE: Final = dict(zip(('"', "'", '\\"', '\\\\\\"'), _STRING_RES[1:], strict=True))
_BLANK_LINES_RE = re.compile(r"(?:[ \t\r]*\n)+")
_YAML_ITEM_RE = re.compile(r"- (?:\\*[\"'])?\Z")
# A failure message joins its lines, so only a value that is already hidden still keeps two records apart.
_HIDDEN_VALUE_RE = re.compile(
    r"(?<![\w\\\"'-])(?P<quote>\\*[\"'])?value(?(quote)(?P=quote)):\s+"
    rf"(?:{_YAML_BLOCK}\s+)?\*{{3}}(?=\s)", re.IGNORECASE
)
# In such a message a dash before a field starts the next record, and three dashes start the next document.
_NEXT_RECORD = r"(?<!\S)(?:-[ \t]+(?:\\*[\"'])?[\w./-]{1,128}(?:\\*[\"'])?:(?=\s)|---(?=\s))"
_NEXT_RECORD_RE = re.compile(_NEXT_RECORD)
# The name between its own hidden value and the next record already has its value, and the other way around.
_SAME_RECORD = rf"(?:(?!{_NEXT_RECORD})[^{{}}\n])*"
_OWN_VALUE = rf"(?<![\w-])value(?:\\*[\"'])?:\s+(?:{_YAML_BLOCK}\s+)?(?:\\*[\"'])?\*{{3}}"
_OWN_VALUE_BEFORE_RE = re.compile(rf"{_OWN_VALUE}{_SAME_RECORD}\Z", re.IGNORECASE)
_OWN_VALUE_AFTER_RE = re.compile(rf"{_SAME_RECORD}{_OWN_VALUE}", re.IGNORECASE)
# An object between two fields of a record does not end it.
_INNER_OBJECT_RE = re.compile(r"\{[^{}]*\}")
_QUOTED_KEY_RE = re.compile(r"(?<!\S)(?P<quote>\\*[\"'])[\w./-]{1,128}(?P=quote):(?=\s)")
# Without the spaces, because a printed record can align its values far to the right.
_MAX_RECORD_GAP: Final = 256
# One printed literal. A quote without its end takes the rest of its line.
_LITERAL_RE = re.compile(
    r"(?P<quote>(?P<escape>\\+)\")(?:[^\"\\\n]|(?!(?P=quote))\\+[^\\\n])*(?:(?P=quote)|\\*$)?"
    r"|\"(?:[^\"\\\n]|\\.)*(?:\"|\\?$)|'[^'\n]*(?:'|$)|-?\d[\w.+-]*|null\b",
    re.MULTILINE,
)
_HARMLESS_LITERALS = ("", "null")
_BOOLEAN_LITERAL_RE = re.compile(r"^(?:true|false)$", re.IGNORECASE)
_TERRAFORM_PLACEHOLDER_RE = re.compile(
    r"^(?:\(known after apply\)|\(sensitive value\)|\(sensitive\)|var\.[\w.-]+|local\.[\w.-]+"
    r"|random_password\.[\w.]+|data\.[\w.]+\.[\w.]+)$",
    re.IGNORECASE,
)
# The start of a line with a list element: a line number of a scan, a plan marker and the quote.
_ELEMENT_LEAD_RE = re.compile(r"[^\w\"'\\]*(?:\d{1,7}[^\w\"'\\]+)?(?=\\*[\"'])")
# A YAML list has no comma.
_ELEMENT_END = r"(?:\s*,)?\s*(?:#.*)?\Z"
_ELEMENT_END_RE = re.compile(_ELEMENT_END)
# Server=db;Uid=app;Pwd=x. In a shell, PWD is a path and stands beside names such as UID and HOST.
_DATABASE_RE = re.compile(
    rf"(?<![\w-]){_DATABASE_KEY}\s*=[^;\n]{{0,256}};|;\s*{_DATABASE_KEY}\s*=", re.IGNORECASE
)
_LOGIN_RE = re.compile(
    r"(?<![\w-])(?:uid|user|username|host)\s*=[^;\n]{0,256};|;\s*(?:uid|user|username|host)\s*=", re.IGNORECASE
)
_CONNECTION_PASSWORD_RE = re.compile(
    r"(?P<name>(?P<before>;\s*)?(?<![\w-])(?:password|pwd)[ \t]*=[ \t]*)"
    # The value ends at the next semicolon or at the quote that closes the text around it.
    rf"(?P<value>(?:(?={_INNER_QUOTE})(?:\\*\"[^\"\n]*(?:\"|$)|'[^'\n]*(?:'|$)))?"
    rf"(?:[^;\"'\\\n]|{_INNER_QUOTE}|\\(?!\\{{0,8}}[\"']))*)", re.IGNORECASE
)
# The start of a YAML line: a line number of a scan, a plan marker and the dash of a list item.
_YAML_LEAD_RE = re.compile(
    r"(?P<gutter>[ \t]*\d{1,7}(?:(?=[ \t|│]|$)|:(?=[ \t]|$))(?:[ \t]*[┌├└\[|│](?=[ \t]|$))?)?"
    r"[ \t|│]*(?P<markers>(?:[-+~][ \t]+)*)"
)
_YAML_FIELD_RE = re.compile(r"(?P<quote>\\*[\"'])?(?P<field>name|key|value)(?(quote)(?P=quote)):(?:[ \t]+|$)", re.IGNORECASE)
_YAML_KEY_RE = re.compile(r"(?:(?P<quote>\\*[\"'])(?:(?!(?P=quote))[^\n]){1,128}(?P=quote)|[\w./-]{1,128}):(?=\s|$)")
# Starts the next document, unless it stands further right than the fields, in a block of text.
_YAML_DOCUMENT_RE = re.compile(r"---(?=\s|\Z)")
# A quoted string, or a comment up to the end of its line. What starts first counts: "a # b" has no comment, and # don't no string.
# A string starts a line or stands after a separator, so the apostrophe in don't opens none.
# It can end on a later line, but not behind a field of a record. Otherwise a stray quote would reach into a later comment.
_FIELD_IN_TEXT = r"(?<![\w-])(?:name|key|value)(?:\\*[\"'])?\s*[=:])"
_NO_FIELD_IN_DOUBLE, _NO_FIELD_IN_SINGLE = rf"(?![^\"\n]*{_FIELD_IN_TEXT}", rf"(?![^'\n]*{_FIELD_IN_TEXT}"
_STRING_OR_COMMENT_RE = re.compile(
    r"(?P<lead>(?:^|\\{1,8}n)[^\w\"'\\#\n]*+(?:\d{1,7}[^\w\"'\\#\n]++)?+|[=:,>\[({][ \t]*+)"
    r"(?:(?P<open>(?P<escape>\\{1,7})?\")"
    r"(?P<inner>(?(escape)(?:[^\"\\\n]|(?:(?P=escape)\\){2}|(?!(?P=open))\\++[^\\\n])*+|(?:[^\"\\\n]|\\[^\n])*+))(?P=open)"
    r"|(?P<single>')(?P<text>(?:[^'\n]|'')*+)'"
    rf"|(?P<open_lines>(?P<escape_lines>\\{{1,7}})?\"){_NO_FIELD_IN_DOUBLE}(?P<double_text>(?(escape_lines)"
    rf"(?:[^\"\\\n]|(?:(?P=escape_lines)\\){{2}}|(?!(?P=open_lines))\\++[^\\\n]|\n{_NO_FIELD_IN_DOUBLE})*+"
    rf"|(?:[^\"\\\n]|\\[^\n]|\\?\n{_NO_FIELD_IN_DOUBLE})*+))(?P=open_lines)"
    rf"|(?P<single_lines>'){_NO_FIELD_IN_SINGLE}(?P<single_text>(?:[^'\n]|''|\n{_NO_FIELD_IN_SINGLE})*+)')(?=[\s,:;)\]}}\\\"']|\Z)"
    r"|(?:(?<!\S)|(?<=\\n))#(?:[^\\\n]|\\(?!n))*", re.MULTILINE
)
# A plan prints this in place of list elements, so the lines around it are not neighbors.
_HIDDEN_ELEMENTS_RE = re.compile(r"# \(\d+ unchanged ")
# Brackets of JSON and of YAML in one line. In "note: a {" the bracket is text, so one that opens a collection stands
# at the start of a line or of a value, or directly before a string or another bracket.
_BRACKET_RE = re.compile(r"[\[\]{}]")
# A line number of a scan is no text of the string around it.
_TEXT_OF_STRING_RE = re.compile(r"((?<=\n)[ \t]*\d{1,7}(?![\w.]))|[^\n]")
_STRING_MARK: Final = "\x01"
_BEFORE_COLLECTION_RE = re.compile(
    rf"(?:(?:{_STRING_MARK}[^{_STRING_MARK}]*{_STRING_MARK}|[\w./-]+)\s*[:=]\s*)?(?:[\w.]+\(\s*)*"
)
_IN_COLLECTION_RE = re.compile(rf"\s*(?:{_STRING_MARK}|\\*[\"']|[\[{{])")
_OPEN_QUOTE_RE = re.compile(r"(?:^|[=:,>\[({])[ \t]*\\*[\"']")
_CODE_RE = re.compile(rf"[^\s{_STRING_MARK}]")
_VALUE_START_RE = re.compile(r"\s*(?=\S)")
_READ_VALUE_RE = re.compile(rf"{_STRING_MARK}|[\[{{]|-?\d|null\b")
_BLOCK_OPENER_RE = re.compile(rf":\s+{_YAML_BLOCK}$")
_DOCUMENT_OPENER_RE = re.compile(r"<<[-~]?\\*[\"']?(\w{1,64})\\*[\"']?[\s)]*$")
# A quoted value that ends on its line, and the rest of one that an earlier line opened.
_CLOSED_QUOTE_RES: Final = {
    '"': re.compile(r"(?:[^\"\\]|\\.)*\"[\s,}\]]*(?:(?<=\s)#.*)?"),
    "'": re.compile(r"(?:[^']|'')*'[\s,}\]]*(?:(?<=\s)#.*)?"),
}
_YAML_BLOCK_RE = re.compile(rf"{_YAML_BLOCK}(?:\s+#.*)?")
# "DB_PASS:" alone on its line. Its value can stand on the next line. These words are headings of other output.
_YAML_OWN_NAME_RE = re.compile(
    rf"(?P<quote>\\*[\"'])?(?!(?:PASS|Secret|{_ERROR_CODE}):)(?P<name>[\w./-]{{1,128}})(?(quote)(?P=quote)):(?:\s+#.*|\s*)$"
)
# The same at the end of a line of JSON: {"password":
_JSON_OWN_NAME_RE = re.compile(
    r"(?:\A(?=\\*[\"'])|[{,])\s*(?P<quote>\\*[\"'])?(?P<name>[\w./-]{1,128})(?(quote)(?P=quote))\s*:\s*$"
)
# A list, a map or an empty value. What stands under it has its own names.
_YAML_NO_SECRET_RE = re.compile(
    r"-(?:\s|$)|[\[{]|(?:null|~|\\*\"\\*\"|'')\s*(?:#.*)?$"
    r"|(?:(?P<quote>\\*[\"'])(?:(?!(?P=quote)).)*(?P=quote)\s*|(?![\\\"'])(?:(?!\s#).)*?):(?=\s|$)"
)
# The end of a line that opens "password: |" or password = <<-EOT, also as $(cat <<EOF or chomp(<<-EOT.
_HEREDOC_OPENER = r"(?:[\w$.]{0,32}\([^\"'\n()]{0,32})?<<[-~]?(?P<mark>\\*[\"'])?(?P<tag>\w{1,64})(?(mark)(?P=mark))[\s)]*$"
_SECRET_BLOCK_RE = re.compile(
    rf"{_NAME_AND_SEPARATOR}(?:(?(equals)(?!)|{_YAML_BLOCK_RE.pattern}\s*$)|{_HEREDOC_OPENER})", re.IGNORECASE
)
_VALUE_HEREDOC_RE = re.compile(rf"(?:\"value\"|value)\s*[=:]\s*{_HEREDOC_OPENER}", re.IGNORECASE)
_MAX_RECORD_LINES: Final = 8
_MAX_REPEAT_LITERALS: Final = 64
_LABEL_DIAGNOSTIC = frozenset(
    {"invalid", "required", "optional", "missing", "incorrect", "expired", "unsupported"}
)
_PROVIDER_DIAGNOSTIC_PHRASE_RE = re.compile(
    r"(?i)\b(?:conflicts with|one of|must be at least|must be lowercase|must be|must not be|"
    r"cannot be|too short|too long|is not valid|unsupported here|engine unsupported)\b"
)
_repeat_literals: ContextVar[set[str] | None] = ContextVar("_repeat_literals", default=None)
_HEREDOC_END_RE = re.compile(r"(\w{1,64})\s*(?:$|[),\]}]|->|#)")
# A scan shows an ellipsis for the lines that it leaves out.
_ELISION_RE = re.compile(r"[ \t.…⋮]*")
# What Terraform prints around source code. It is never inside a value.
_MESSAGE_RE = re.compile(r"(?:│ )?(?:Error: |  on \S.* line \d{1,7}(?:, in .+)?:)")
# One string with line breaks written as \n.
_ESCAPED_LINES_RE = re.compile(r"(?<!\\)\"((?:[^\"\\\n]|\\.)*)(\"|\\?$)", re.MULTILINE)
_ESCAPED_BREAK_RE = re.compile(r"(?<!\\)((?:\\+r)?\\+n)")
# Each string inside another one doubles the backslashes. For the backslashes of a line break or a tab in one string:
# how that string writes them, and the strings inside it. The next number of backslashes belongs to those.
_ESCAPED_SPACE_RES: Final = {depth: re.compile(rf"(?<!\\)\\{{{depth}}}([nrt])") for depth in (1, 2, 4)}
_INNER_STRING_RES: Final = {
    depth: re.compile(
        rf"(?<!\\)(?P<quote>\\{{{2 * depth - 1}}}\")(?P<text>(?:[^\"\\\n]|(?!(?P=quote))\\++[^\\\n])*+)(?P=quote)"
    ) for depth in (1, 2)
}
# The line of a plan that opens a string of several lines. Its text ends where the name of the attribute starts.
_PLAN_HEREDOC_RE = re.compile(
    r"(?P<lead> *(?:(?:-/\+|\+/-|<=|[-+~]) +)?)(?:[^ ].*)?<<[-~]?EOT(?: +# (?:forces replacement|whitespace changes))?\r?"
)
# Stands for one line of such a string while the text around it is read.
_HELD_LINE_RE = re.compile(r"\x00(\d+)\x00")
_LAST_FLAG_RE = re.compile(rf"\\*[\"'](--[\w-]{{1,128}})\\*[\"']{_ELEMENT_END}")


def _hide_quoted_scheme(match: re.Match[str]) -> str:
    if match["scheme"].lower() == "basic" and not _LONG_BASE64_RE.search(match["value"]):
        # Prose such as: Basic "authentication" is on.
        before = match.string[max(0, match.start() - 128):match.start()]
        if not _SECRET_LABEL_RE.search(before):
            return match[0]
    _note_repeat_literal(match["value"])
    return f"{match['scheme']} {_REDACTED}"


def _hide_scheme(match: re.Match[str]) -> str:
    space = match[2] if "\n" in match[2] else " "
    _note_repeat_literal(match.string[match.end(2) : match.end()])
    return f"{match[1]}{space}{_REDACTED}"


def _redact_uri_password(match: re.Match[str]) -> str:
    """Hide a URI userinfo password and remember it for repeat redaction elsewhere in the capture."""
    _note_repeat_literal(match.group(2))
    return f"{match.group(1)}{_REDACTED}@"


def _redact_uri_password_cut(match: re.Match[str]) -> str:
    _note_repeat_literal(match.group(2))
    return f"{match.group(1)}{_REDACTED}"


def redact_secret_shapes(value: str) -> str:
    """Redact the secrets that their own format gives away, whatever stands before them."""
    text = _PRIVATE_KEY_RE.sub(_REDACTED, value)
    text = _QUOTED_SCHEME_RE.sub(_hide_quoted_scheme, text)
    text = _URI_CREDENTIAL_RE.sub(_redact_uri_password, text)
    text = _WEBHOOK_URL_RE.sub(rf"\1{_REDACTED}", text)
    text = _BASIC_RE.sub(_hide_scheme, _BEARER_RE.sub(_hide_scheme, text))
    text = _AWS_ACCESS_KEY_RE.sub(_REDACTED, text)
    return _CUT_GITHUB_TOKEN_RE.sub(_REDACTED, _GITHUB_TOKEN_RE.sub(_REDACTED, text))


def redact_text(value: str) -> str:
    """Redact recognized secrets without bounding, for text with its own length limit."""
    text = _PRIVATE_KEY_RE.sub(_REDACTED, value)
    text = _QUOTED_SCHEME_RE.sub(_hide_quoted_scheme, text)
    text = _URI_CREDENTIAL_RE.sub(_redact_uri_password, text)

    def replace_labeled(match: re.Match[str]) -> str:
        raw_value = match.group("value")
        # The quote at the end closes the text around the value, unless the value opened it.
        closing = re.search(r"(?<!\\)\\*[\"'][).:]*\Z", raw_value)
        end = closing[0] if closing else ""
        if end == raw_value:
            return match[0]
        prefix = match.group("prefix")
        colon_label = ":" in prefix and "=" not in prefix
        label = re.search(_SECRET_WORDS, prefix, re.IGNORECASE)
        label_name = label[0] if label else ""
        quote = raw_value[0] if raw_value[0] in "\"'" else ""
        line_end = match.string.find("\n", match.start("value"))
        if line_end == -1:
            line_end = len(match.string)
        line_tail = match.string[match.start("value") : line_end]
        if colon_label and _colon_label_tail_is_provider_prose(
            label_name, line_tail, quoted=bool(quote)
        ):
            return match[0]
        if quote and end[:1] == quote:
            end = end[1:]
        more_lines = f"\n{_REDACTED}" * raw_value.count("\n")
        if _secret_value_material(raw_value, from_label=colon_label, name=label_name):
            _note_repeat_literal(raw_value, from_label=colon_label, name=label_name)
        return f"{prefix}{quote}{_REDACTED}{quote}{end}{more_lines}"

    return redact_secret_shapes(_LABELED_SECRET_RE.sub(replace_labeled, text))


def _plan_strings(lines: list[str]) -> Iterator[tuple[int, int, int]]:
    """Yield the first line, the end and the column of the change marker of every string with changed lines.

    Terraform and OpenTofu print the marker two columns after the attribute name and the text four columns after it.
    """
    index = 0
    while index < len(lines):
        opener = _PLAN_HEREDOC_RE.fullmatch(lines[index])
        index += 1
        if opener is None:
            continue
        start, column = index, len(opener["lead"]) + 2
        native = re.compile(rf" {{{column}}}[-+ ](?: |\r?\Z)")
        changed = False
        while index < len(lines) and (native.match(lines[index]) or not lines[index].strip()):
            changed |= lines[index][column:column + 1] in {"-", "+"}
            index += 1
        if changed and (index == len(lines) or lines[index].startswith(" " * (column - 2) + "EOT")):
            yield start, index, column


def _redact_side(lines: list[str]) -> list[str]:
    """Apply every rule to the old or the new text of one string. Keeps every line."""
    if not lines:
        return []
    text = "\n".join(lines)
    for rule in (_PRIVATE_KEY_RE, _CUT_PRIVATE_KEY_RE):
        text = rule.sub(lambda match: "\n".join(map(_hide_line, match[0].split("\n"))), text)
    text = redact_neighbor_secrets(redact_secret_shapes(text))
    shown = redact_text("\n".join(map(redact_named_secrets, text.split("\n")))).split("\n")
    # Keys inside each other become one line. Then no line has a known place, so all of them are hidden.
    return shown if len(shown) == len(lines) else [_hide_line(line) for line in lines]


def redact_each_side(text: str, redact: Callable[[str], str]) -> str:
    """Apply a redactor to text in which a plan can show the changed lines of a string.

    The old and the new text of that string are two documents. Each one is read alone, and a line loses what
    either of them hides. The redactor sees one placeholder for each of these lines.
    """
    lines = text.split("\n")
    held: list[str] = []
    for start, end, column in _plan_strings(lines):
        # A string after a marker can be one element of a list. Without the marker nothing would say so.
        body = [(line[:column + 2], _redact_quoted_assignments(line)[column + 2:]) for line in lines[start:end]]
        shown = [code for _, code in body]
        for other in ("+", "-"):
            places = [at for at, (lead, _) in enumerate(body) if lead[column:column + 1] != other]
            for at, code in zip(places, _redact_side([body[at][1] for at in places]), strict=True):
                if shown[at] not in (body[at][1], code) and code != body[at][1]:
                    code = _hide_line(code)  # each side hides another part of this line
                if code != body[at][1]:
                    shown[at] = code
        for at, (lead, code) in enumerate(body):
            if code.strip():
                lines[start + at] = f"{lead}\0{len(held)}\0"
                held.append(shown[at])
    if not held:
        return redact(text)
    return _HELD_LINE_RE.sub(
        lambda match: held[int(match[1])] if int(match[1]) < len(held) else match[0], redact("\n".join(lines))
    )


def redact_split_secrets(value: str) -> str:
    """Redact what can only be recognized before the text is split into lines."""
    return redact_each_side(value, _redact_split)


def _redact_split(value: str) -> str:
    return _CUT_PRIVATE_KEY_RE.sub(_REDACTED, redact_neighbor_secrets(redact_secret_shapes(value)))


def names_a_secret(name: str) -> bool:
    """Say whether a value under this name is a secret."""
    return bool(_SECRET_NAME_RE.search(name)) and not _DESCRIBES_SECRET_RE.search(name)


def _redact_escaped_lines(text: str) -> str:
    """Redact quoted strings that embed line breaks, including a plan arrow's new value."""
    parts: list[str] = []
    copied = 0
    for match in _ESCAPED_LINES_RE.finditer(text):
        parts.append(text[copied : match.start()])
        inner = match.group(1)
        if "\\n" in inner or "\\r" in inner:
            parts.append(_hide_escaped_blocks(match))
        else:
            parts.append(match[0])
        copied = match.end()
    parts.append(text[copied:])
    return "".join(parts)


def redact_neighbor_secrets(text: str) -> str:
    """Redact the values that a neighboring field or list element names. Keeps every line.

    Plan markers can stand between the name and the value, and a value can show its old and new side.
    """
    text = _redact_escaped_lines(_redact_blocks(text))
    text = _redact_quoted_assignments(text)
    text = "\n".join(_redact_connection_passwords(line) for line in text.split("\n"))
    for rule in (_NAMED_SECRET_RE, _SECRET_FLAG_RE):
        text = rule.sub(_hide_spanning_value, text)
    return _redact_flag_lines(_redact_record_values(_redact_yaml_records(_redact_new_values(text))))


def _redact_quoted_assignments(text: str) -> str:
    parts, copied = [], 0
    while match := _QUOTED_ASSIGNMENT_RE.search(text, copied):
        end = match.end()
        if not _is_element(match):
            rule = _CONNECTION_VALUE_RE if _CONNECTION_NAME_RE.fullmatch(match["name"]) else _COMMAND_VALUE_RE
            shown = rule.match(match["value"])
            end = match.start("value") + (shown.end() if shown else 0)
        # The comma at the end separates this string from the next one in some lists.
        comma = "," if text.endswith(",", match.start("value"), end) else ""
        hidden = _REDACTED if end > match.start("value") else ""
        if hidden and names_a_secret(match["name"]):
            _note_repeat_literal(match["value"][: end - match.start("value")])
        parts.append(f"{text[copied:match.start('value')]}{hidden}{comma}")
        copied = end
    return "".join([*parts, text[copied:]])


def _is_element(match: re.Match[str]) -> bool:
    """Say whether this string is one element of a list, and not a command with more fields."""
    before = match.string[max(0, match.start() - _MAX_ELEMENT_LEAD):match.start()]
    if _BEFORE_COMMAND_RE.search(before):
        return False
    if _BEFORE_ELEMENT_RE.search(before):
        return True
    return not _BEFORE_FIELD_VALUE_RE.search(before) and bool(_AFTER_ELEMENT_RE.match(match.string, match.end()))


def _hide_escaped_blocks(match: re.Match[str]) -> str:
    return f'"{_redact_string(match[1])}{match[2]}'


def _redact_string(text: str, depth: int = 1) -> str:
    """Hide the secrets in the text of one string, where line breaks and tabs are written as \\n and \\t.

    A string inside this one is a text of its own. So a line break in a note does not end a line of its record.
    """
    inner = _INNER_STRING_RES.get(depth)
    if inner:
        text = inner.sub(lambda match: f"{match['quote']}{_redact_string(match['text'], 2 * depth)}{match['quote']}", text)
    parts = _split_lines_of_string(text, depth)
    if len(parts) > 1:
        # Every line keeps its place, so each one gets back the line break it was written with.
        parts[::2] = _redact_yaml_records(_redact_blocks("\n".join(parts[::2]))).split("\n")
        text = "".join(parts)
    # YAML is never indented with tabs, so a tab is a space that says nothing about the place of a field.
    spaced = _ESCAPED_SPACE_RES[depth].sub(lambda match: " " * depth + {"n": "\n", "r": " ", "t": "\v"}[match[1]], text)
    return text if spaced == text else _redact_record_values(text, spaced)


def _split_lines_of_string(text: str, depth: int) -> list[str]:
    """Return the lines of this string, and between them the line breaks as they are written."""
    inner = _INNER_STRING_RES.get(depth)
    strings = [match.span() for match in inner.finditer(text)] if inner else []
    parts, copied, at = [], 0, 0
    for line_break in _ESCAPED_BREAK_RE.finditer(text):
        while at < len(strings) and strings[at][1] <= line_break.start():
            at += 1
        is_inside = at < len(strings) and strings[at][0] < line_break.start()
        # More backslashes than this string writes: the line break belongs to the string inside it.
        if not is_inside or not line_break[0].endswith("\\" * (depth + 1) + "n"):
            parts += [text[copied:line_break.start()], line_break[0]]
            copied = line_break.end()
    return [*parts, text[copied:]]


@dataclass(frozen=True)
class _Line:
    """One line of code, with the line number of a scan set apart."""

    text: str
    start: int
    gutter: int

    @classmethod
    def read(cls, text: str) -> _Line:
        lead = _YAML_LEAD_RE.match(text)
        assert lead is not None  # the pattern accepts every line
        return cls(text, lead.end(), len(lead["gutter"] or ""))

    @property
    def code(self) -> str:
        return self.text[self.start:]

    def below(self, opener: _Line) -> str:
        """Return the text of this line in a value. Without a line number before its name, a number is text."""
        return self.text[self.gutter if opener.gutter else 0:].lstrip(" \t│")

    def is_right_of(self, other: _Line) -> bool:
        if not other.gutter:
            # Then a number at the start of this line is content and not a line number.
            start = len(self.text) - len(self.text.lstrip()) if self.gutter else self.start
            return start > other.start
        # Line numbers that are not aligned move the code by one column from 9 to 10.
        return self.start > other.start and self.start - self.gutter > other.start - other.gutter

    def is_level_with(self, other: _Line) -> bool:
        if self.start == other.start:
            return True
        return bool(self.gutter and other.gutter) and self.start - self.gutter == other.start - other.gutter


class _YamlScalar:
    """One YAML value, read line by line. It says whether a line that starts with # is part of it or a comment."""

    def __init__(self) -> None:
        self._started = False
        self._quote: re.Pattern[str] | None = None
        self.holds_comments = False

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def is_quote_open(self) -> bool:
        return self._quote is not None

    def end_block(self) -> None:
        """A comment further left ends a block. A quoted value ends at its quote."""
        self.holds_comments = self.is_quote_open

    def read(self, code: str) -> None:
        """Read the next line of the value. A comment before the value does not start it."""
        code = code.strip()
        if not code or (not self._started and code.startswith("#")):
            return
        if not self._started:
            self._started = True
            # In a block everything is text. A quote that is not read here keeps all lines as text.
            self.holds_comments = code.startswith(("|", ">", "&", "!", "\\", '"', "'"))
            self._quote = _CLOSED_QUOTE_RES.get(code[0])
            code = code[1:] if self._quote else code
        if self._quote and self._quote.fullmatch(code):
            self._quote, self.holds_comments = None, False


def _redact_blocks(text: str) -> str:
    """Hide the lines below a secret name: a YAML block, a heredoc or a value on the next line. Keeps every line."""
    lines = text.split("\n")
    read = [_Line.read(line) for line in lines]
    ends: dict[str, list[int]] = {}
    for index, line in enumerate(read):
        if end := _HEREDOC_END_RE.match(line.code):
            ends.setdefault(end[1], []).append(index)
    index = 0
    while index < len(lines):
        found = _SECRET_BLOCK_RE.search(lines[index])
        opener = found or _VALUE_HEREDOC_RE.match(read[index].code)
        if opener is None:
            first = _own_value_start(read, index)
            if first is None:
                _hide_json_value(lines, read, index)
                index += 1
            else:
                stop = _quote_end(read, index, first, _block_end(read, index, first, None, None))
                index = _hide_lines(lines, read, index, first, stop, _YamlScalar())
            continue
        own_ends = ends.get(opener["tag"] or "", [])
        place = bisect.bisect_right(own_ends, index)
        close = own_ends[place] if place < len(own_ends) else None
        if found or _is_named_beside(read, index, close):
            index = _hide_lines(lines, read, index, index + 1, _block_end(read, index, index + 1, opener["tag"], close))
        else:
            index += 1
    return "\n".join(lines)


def _hide_lines(
    lines: list[str], read: list[_Line], opener: int, first: int, stop: int, scalar: _YamlScalar | None = None
) -> int:
    """Hide these lines of the value that the opener names, in place. Returns the first line after them.

    A comment after the scalar stays. Without a scalar every line is part of the value.
    """
    for hidden in range(first, stop):
        # Only a numbered block has line numbers. Elsewhere a number is part of the value.
        gutter = read[hidden].gutter if read[opener].gutter else 0
        if scalar:
            code = read[hidden].below(read[opener])
            if code.startswith("#") and not scalar.holds_comments:
                continue
            scalar.read(code)
        lines[hidden] = lines[hidden][:gutter] + _hide_line(lines[hidden][gutter:])
    return stop


def _own_value_start(read: list[_Line], index: int) -> int | None:
    """Return the line on which the value of "DB_PASS:" starts, if it is one value below its name."""
    opener = read[index]
    name = _YAML_OWN_NAME_RE.match(opener.code)
    if name is None or not names_a_secret(name["name"]):
        return None
    for near in range(index + 1, len(read)):
        line = read[near]
        code = line.below(opener)
        if not code.strip() or code.startswith("#"):
            continue
        if bool(opener.gutter) > bool(line.gutter) or not line.is_right_of(opener) or _MESSAGE_RE.match(line.text):
            return None
        return None if _YAML_NO_SECRET_RE.match(code) else near
    return None


def _hide_json_value(lines: list[str], read: list[_Line], index: int) -> None:
    """Hide the value of {"password": when it stands on a later line, in place. The rest of that line stays."""
    opener = read[index]
    name = None if opener.code.startswith("#") else _JSON_OWN_NAME_RE.search(_without_comments(opener.code))
    if name is None or not names_a_secret(name["name"]):
        return
    for near in range(index + 1, len(read)):
        code = read[near].below(opener)
        if not code.strip() or code.startswith("#"):
            continue
        literal = _LITERAL_RE.match(code)
        if literal is None or re.match(r"\s*:", code[literal.end():]):
            return
        lead = lines[near][:len(lines[near]) - len(code)]
        lines[near] = f"{lead}{_hide_literal(literal[0])}{code[literal.end():]}"
        quote = re.match(r"\\*[\"']", literal[0])
        if quote and (len(literal[0]) == len(quote[0]) or not literal[0].endswith(quote[0])):
            _hide_lines(lines, read, index, near + 1, _quote_end(read, index, near, near + 1))
        return


def _block_end(read: list[_Line], index: int, first: int, tag: str | None, close: int | None) -> int:
    """Return the first line after the content, which starts at the first line. Without a closing line the indentation decides."""
    opener = read[index]
    edge: _Line | None = None
    for near in range(first, len(read)):
        line = read[near]
        if near == close or _MESSAGE_RE.match(line.text):
            return near
        if opener.gutter and not line.gutter:
            if _ELISION_RE.fullmatch(line.text):
                continue
            return near
        if not line.code.strip():
            continue
        if tag is None:
            if not line.is_right_of(opener):
                return near
        elif line.start < opener.start and (end := _HEREDOC_END_RE.match(line.code)) and end[1] == "EOT":
            return near  # the end of a plan value around this block
        elif close is None:
            # The content can stand further left than its name, as in <<EOT at the start of the line.
            edge = edge or line
            if not line.is_right_of(opener) and edge.start > line.start:
                return near
    return len(read)


def _quote_end(read: list[_Line], index: int, first: int, stop: int) -> int:
    """Return the first line after a quoted value. Its later lines can stand further left than the indentation allows."""
    scalar = _YamlScalar()
    for line in read[first:stop]:
        scalar.read(line.below(read[index]))
    quote = read[first].below(read[index])[:1]
    for near in range(stop, len(read) if scalar.is_quote_open else stop):
        # The first quote closes the value, or it belongs to other text and the value has no end.
        if quote in read[near].text:
            scalar.read(read[near].below(read[index]))
            return stop if scalar.is_quote_open else near + 1
    return stop


def _is_named_beside(read: list[_Line], index: int, close: int | None) -> bool:
    """Say whether a name field of the same record, before or after this value, names a secret."""
    after = range(close + 1, min(close + _MAX_RECORD_LINES, len(read))) if close is not None else range(0)
    for side in (range(index - 1, max(index - _MAX_RECORD_LINES, -1), -1), after):
        for near in side:
            if read[near].code.startswith("#"):
                continue
            if not read[near].is_level_with(read[index]):
                break
            if _YAML_DOCUMENT_RE.match(read[near].code):
                break
            field_match = _RECORD_FIELD_RE.match(read[near].code.removeprefix('"'))
            if field_match:
                if field_match[1].lower() == "value":
                    break
                names = _literals_at(read[near].code.removeprefix('"'), field_match.end())
                if any(names_a_secret(_bare(name[0])) for name in names):
                    return True
    return False


def _redact_connection_passwords(line: str) -> str:
    """Hide Pwd=x in a database connection string, up to its semicolon."""
    is_database = bool(_DATABASE_RE.search(line))
    if not is_database and not _LOGIN_RE.search(line):
        return line

    def hide(match: re.Match[str]) -> str:
        value = match["value"].strip()
        in_list = match["before"] or line.startswith(";", match.end())
        is_path = re.match(r"\\*[\"']?[/~$]", value)
        if not value or not in_list or (is_path and not is_database):
            return match[0]
        _note_repeat_literal(match["value"])
        return f"{match['name']}{_REDACTED}"

    return _CONNECTION_PASSWORD_RE.sub(hide, line)


def _hide_spanning_value(match: re.Match[str]) -> str:
    """Hide a quoted value of several lines. Each line keeps its place, and an open quote hides nothing."""
    value, quote = match["value"], re.match(r"\\*[\"']", match["value"])
    if not quote or "\n" not in value or not value.endswith(quote[0]):
        return match[0]
    if not re.match(r"[\s,;)\]}\\\"']|\Z", match.string[match.end():match.end() + 1]):
        return match[0]
    # In "run --password=" the quote closes the string around the name, and the next lines are other fields.
    before = match.string[match.string.rfind("\n", 0, match.start()) + 1:match.start("value")]
    if re.sub(r"\\.", "", before).count("\"") % 2:
        return match[0]
    rest = [_hide_line(line) for line in value.split("\n")[1:]]
    return "\n".join([f"{match['name']}{match['separator']}{quote[0]}{_REDACTED}{quote[0]}", *rest])


def _hide_line(line: str) -> str:
    lead = re.match(r"[ \t]*(?:[-+~][ \t]+)?", line)
    assert lead is not None  # the pattern accepts every line
    return lead[0] + _REDACTED if line.strip() else line


class _FlowLayout:
    """Where the records of a JSON text end, and those of YAML in brackets: at a bracket outside strings and comments.

    The fields of such a record can start in the same column as those of the next one. Every heredoc and every
    YAML block is a text of its own. Without proof two fields stand in the same record. A text with added lines
    gives none, because a record can go on behind a line of the other side. The sides of a changed plan string are
    read alone before this.
    """

    def __init__(self, text: str) -> None:
        # The innermost open bracket before each line and the last character of the code before it.
        self._places: dict[int, tuple[int | None, str]] = {}
        # The line of each bracket, and the line on which it is closed.
        self._opened: list[int] = []
        self._closed: dict[int, int] = {}
        self._doubts: list[int] = []
        if not re.search(r"[\[{]", text):
            return
        self._lines = _without_comments(text, mark_strings=True).split("\n")
        self._read = [_Line.read(line) for line in self._lines]
        self._read_brackets(*self._documents())
        shown = text.split("\n")
        self._doubts = [
            index for index, line in enumerate(self._read)
            if _OPEN_QUOTE_RE.search(line.code) or self._starts_unread_record(shown, index)
        ]

    def _starts_unread_record(self, shown: list[str], index: int) -> bool:
        """Say whether a record starts behind the start of this line and one of its fields has no quotes.

        No rule reads such a record: one wants quotes or a number, and the other one a line for each field.
        """
        start = self._read[index].start
        first = _CODE_RE.search(self._lines[index], start)
        places = [
            match.end() for match in _RECORD_FIELD_RE.finditer(shown[index], start)
            if first and first.start() < match.start() and self._is_field(index, match.start())
        ]
        if not places:
            return False
        if any(self._has_plain_value(index, place) for place in places):
            return True
        record = self._places.get(index + 1, (None, ""))[0]
        for near in range(index + 1, min(index + 1 + _MAX_RECORD_LINES, len(shown))):
            if record is None or self._closed.get(record, near) < near:
                break
            field_match = _YAML_FIELD_RE.match(shown[near], self._read[near].start)
            if field_match and self._places.get(near, (None, ""))[0] == record and self._has_plain_value(near, field_match.end()):
                return True
        return False

    def _is_field(self, index: int, place: int) -> bool:
        """Say whether the field name at this place is no word in a string or in a comment."""
        code = self._lines[index]
        return code[place] != " " or code[place - 1:place] == _STRING_MARK

    def _has_plain_value(self, index: int, place: int) -> bool:
        for line in self._read[index:index + 1 + _MAX_RECORD_LINES]:
            if value := _VALUE_START_RE.match(line.text, place if line is self._read[index] else line.start):
                return not _READ_VALUE_RE.match(line.text, value.end())
        return True

    def _documents(self) -> tuple[list[int], set[int]]:
        """Return the heredoc or the YAML block of each line, and the ones with added lines."""
        documents: list[int] = []
        changed: set[int] = set()
        count = 0
        # The closing tag of a heredoc, or the line of the field that a block belongs to.
        open_documents: list[tuple[int, str, _Line | None]] = [(0, "", None)]
        for line in self._read:
            code = line.code.strip()
            while code and (block := open_documents[-1][2]) and not line.is_right_of(block):
                open_documents.pop()
            if len(open_documents) > 1 and code in {open_documents[-1][1], "EOT"}:
                open_documents.pop()
            documents.append(open_documents[-1][0])
            if line.text[line.gutter:line.start].lstrip(" \t|│").startswith("+"):
                changed.add(documents[-1])
            if opener := _DOCUMENT_OPENER_RE.search(code):
                count += 1
                open_documents.append((count, opener[1], None))
            elif _BLOCK_OPENER_RE.search(code):
                count += 1
                open_documents.append((count, "", line))
        return documents, changed

    def _read_brackets(self, documents: list[int], changed: set[int]) -> None:
        open_brackets: dict[int, list[tuple[int, str]]] = {}
        last: dict[int, str] = {}
        for index, document in enumerate(documents):
            if document in changed:
                continue
            code = self._read[index].code
            brackets = open_brackets.setdefault(document, [])
            self._places[index] = (brackets[-1][0] if brackets else None, last.get(document, ""))
            closed_at = -1
            for bracket in _BRACKET_RE.finditer(code):
                if bracket[0] in "]}":
                    if brackets and brackets[-1][1] == bracket[0]:
                        self._closed[brackets.pop()[0]] = index
                        closed_at = bracket.end()
                elif (
                    brackets
                    or (closed_at >= 0 and code[closed_at:bracket.start()].strip() in {"", ","})
                    or _IN_COLLECTION_RE.match(code, bracket.end())
                    or _BEFORE_COLLECTION_RE.fullmatch(code, 0, bracket.start())
                ):
                    brackets.append((len(self._opened), "]" if bracket[0] == "[" else "}"))
                    self._opened.append(index)
            if code.strip():
                last[document] = code.rstrip()[-1]

    def _has_doubt(self, first: int, last: int) -> bool:
        return bisect.bisect_left(self._doubts, first) < bisect.bisect_right(self._doubts, last)

    def _holds_field(self, line: int) -> bool:
        """Say whether the field at the start of this line stands in brackets, and not in a plain text with one."""
        bracket, last = self._places.get(line, (None, ""))
        return bracket is not None and last in {",", "[", "{"} and not self._has_doubt(line, line)

    def separates(self, first: int, last: int) -> bool:
        """Say whether the record of the first line ends before the field on the last line."""
        if not self._holds_field(first) or not self._holds_field(last) or self._has_doubt(first, last):
            return False
        old, new = self._places[first][0], self._places[last][0]
        return old is not None and new is not None and self._closed.get(old, last) < last and self._opened[new] >= first

    def starts_value(self, opener: int, line: int) -> bool:
        """Say whether this line starts the value of a field in brackets. There it can stand in any column."""
        return self._holds_field(opener) and line in self._places and not self.ends_value(opener, line)

    def ends_value(self, opener: int, line: int) -> bool:
        """Say whether a value in brackets has its end before this line."""
        if not self._holds_field(opener) or line not in self._places:
            return False
        (around, _), (inner, last) = self._places[opener], self._places[line]
        if inner != around and (around is None or self._closed.get(around, line) >= line):
            return False  # the value is a collection that is still open
        return last in {",", "[", "{", "]", "}"} or self._read[line].code.lstrip()[:1] in {",", "]", "}"}

    def record_end(self, opener: int, line: int, start: int) -> tuple[int, int] | None:
        """Return the place of the bracket that ends the record of this field, if it is on this line, and of the last code."""
        if not self._holds_field(opener) or self._has_doubt(line, line) or line not in self._places:
            return None
        if line != opener and self._places[line][0] != self._places[opener][0]:
            return None
        code, depth = self._lines[line], 0
        for bracket in _BRACKET_RE.finditer(code, start):
            depth += 1 if bracket[0] in "[{" else -1
            if depth < 0:
                return bracket.start(), len(code.rstrip())
        return None


@dataclass
class _YamlRecord:
    column: int
    first: int
    side: str = ""
    is_named: bool = False
    is_secret: bool = False
    values: list[tuple[int, int]] = field(default_factory=list)
    more_lines: list[tuple[int, int]] = field(default_factory=list)

    def read_name(self, text: str) -> None:
        name = _bare(re.split(r"(?:\A|\s)#", text, maxsplit=1)[0].strip().rstrip(","))
        self.is_secret |= names_a_secret(name) and not re.search(r"\s", name)


def _redact_yaml_records(text: str) -> str:
    """Hide the value beside "name: DB_PASS" in YAML, where neither needs quotes."""
    # A carriage return before the line break is no part of a name or a value.
    ends = ["\r" if line.endswith("\r") else "" for line in text.split("\n")]
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    leads = []
    for line in lines:
        lead = _YAML_LEAD_RE.match(line)
        assert lead is not None  # the pattern accepts every line
        leads.append(lead)
    _hide_yaml_values(lines, leads, [lead.end() for lead in leads])
    if len({len(lead["gutter"]) for lead in leads if lead["gutter"]}) > 1:
        # Line numbers that are not aligned move the code by one column from 9 to 10.
        _hide_yaml_values(lines, leads, [lead.end() - len(lead["gutter"] or "") for lead in leads])
    return "\n".join(line + end for line, end in zip(lines, ends, strict=True))


def _hide_yaml_values(lines: list[str], leads: list[re.Match[str]], columns: list[int]) -> None:
    """Hide the values of every record with a secret name, in place.

    The fields of one record start in the same column. A list item, a line further left or its bracket ends it.
    """
    flow = _FlowLayout("\n".join(lines))
    records: list[_YamlRecord] = []
    open_records: list[_YamlRecord] = []
    # A changed first line shows one item twice, and the unchanged name after both belongs to its old and new side.
    other_sides: dict[int, _YamlRecord] = {}
    # The record whose last field can go on, the line of that field and whether it is a name.
    continued: _YamlRecord | None = None
    opener, is_name, name_side = 0, False, ""
    scalar = _YamlScalar()

    def share_secret(record: _YamlRecord, side: str) -> None:
        if record.is_secret and not side and record.column in other_sides:
            other_sides[record.column].is_secret = True

    previous: tuple[int, list[str]] | None = None
    for index, (line, lead, column) in enumerate(zip(lines, leads, columns, strict=True)):
        if continued and not is_name and lead["gutter"] and not leads[opener]["gutter"]:
            # The value has no line number, so a number further right on a later line is part of it.
            if len(line) - len(line.lstrip()) > continued.column and not flow.ends_value(opener, index):
                continued.more_lines.append((index, opener))
                scalar.read(line)
                continue
        if not lead.string[lead.end():].strip():
            continue
        markers = lead["markers"].split()
        # A removed line has its marker further away: "-   value: x".
        is_item = lead["markers"].endswith("- ")
        if line.startswith("#", lead.end()) and not is_item:
            # A comment can stand in any column, so it ends no record.
            if continued and column <= continued.column:
                scalar.end_block()
            elif continued and not is_name and scalar.holds_comments:
                continued.more_lines.append((index, opener))
            continue
        side = markers[0] if len(markers) > is_item else ""
        # An old and a new first line, "- - name: a" and "+ - name: b", start the same item.
        same_item = is_item and markers == ["+", "-"] and previous == (column, ["-", "-"])
        previous = (column, markers)
        edge = column - 2 if is_item and not same_item else column
        ended = None
        while open_records and open_records[-1].column > edge:
            ended = open_records.pop()
        if continued and (
            not flow.ends_value(opener, index) if edge > continued.column
            else not scalar.is_started and flow.starts_value(opener, index)
        ):
            code = line[lead.end():]
            if not is_name:
                continued.more_lines.append((index, opener))
                scalar.read(line[len(lead["gutter"] or ""):].lstrip(" \t│"))
                continue
            # A list or a map below "name:" is no name, and it can hold records of its own.
            if not is_item and not _YAML_NO_SECRET_RE.match(code):
                end = flow.record_end(opener, index, lead.end())
                continued.read_name(line[lead.end():end[0]] if end else code)
                share_secret(continued, name_side)
                scalar.read(code)
                continue
        continued = None
        if _YAML_DOCUMENT_RE.match(line, lead.end()):
            open_records = [record for record in open_records if record.column < column]
            other_sides.clear()
            continue
        if is_item and not same_item:
            other_sides.pop(column, None)
            if ended and ended.column == column and not ended.is_named and {ended.side, side} == {"-", "+"}:
                other_sides[column] = ended
        found = _YAML_FIELD_RE.match(line, lead.end())
        if not found:
            continue
        if open_records and open_records[-1].column == column and flow.separates(open_records[-1].first, index):
            open_records.pop()
        if not open_records or open_records[-1].column != column:
            open_records.append(_YamlRecord(column, index, side=side))
            records.append(open_records[-1])
        record = open_records[-1]
        if found["field"].lower() != "value":
            end = flow.record_end(index, index, found.end())
            name = (line[found.end():end[0]] if end else line[found.end():]).strip()
            record.is_named = True
            record.read_name(name)
            share_secret(record, side)
            if not name or name.startswith("#") or _YAML_BLOCK_RE.fullmatch(name):
                continued, opener, is_name, name_side, scalar = record, index, True, side, _YamlScalar()
                scalar.read(name)
        elif not (found["quote"] and line.startswith(("{", "["), found.end())):
            # A JSON object or list has its own fields.
            record.values.append((index, found.end()))
            continued, opener, is_name, scalar = record, index, False, _YamlScalar()
            scalar.read(line[found.end():])
    for record in records:
        if not record.is_secret:
            continue
        for index, start in record.values:
            end = flow.record_end(index, index, start)
            rest = lines[index][end[0]:end[1]] if end else ""
            value = (lines[index][start:end[0]] if end else lines[index][start:]).strip()
            if re.match(r"#+(?:\s|\Z)", value):
                continue  # the value stands on a later line
            # JSON writes a comma after the value, and its keys have quotes.
            is_json = re.match(r"\\*[\"']", lines[index][leads[index].end():])
            comma = "," if value.endswith(",") and is_json else ""
            value = value.removesuffix(comma)
            if _bare(value) not in (*_HARMLESS_LITERALS, "~") and not _YAML_BLOCK_RE.fullmatch(value):
                quote = re.match(r"\\*[\"']", value)
                # Inside a string the quotes of the keys have backslashes, and so have these.
                mark = quote[0] if quote else f'{is_json[0][:-1]}"' if is_json and (comma or rest) else ""
                lines[index] = f"{lines[index][:start]}{mark}{_REDACTED}{mark}{comma}{rest}"
        # Only a numbered record has line numbers. Elsewhere a number is part of the value.
        numbered = all(leads[index]["gutter"] for index, _ in record.values)
        for index, opener in record.more_lines:
            gutter = len(leads[index]["gutter"] or "") if numbered else 0
            end = flow.record_end(opener, index, leads[index].end())
            rest = lines[index][end[0]:end[1]] if end else ""
            lines[index] = lines[index][:gutter] + _hide_line(lines[index][gutter:]) + rest


def _bare(literal: str) -> str:
    return literal.strip("\\\"'")


def _hide_literal(literal: str, mark: str = '"') -> str:
    if _bare(literal) in _HARMLESS_LITERALS:
        return literal
    _note_repeat_literal(literal)
    quote = re.match(r"\\*[\"']", literal)
    mark = quote[0] if quote else mark
    return f"{mark}{_REDACTED}{mark}"


def _literals_at(text: str, start: int) -> list[re.Match[str]]:
    """Read the literal at this place, and the new one after an arrow."""
    found: list[re.Match[str]] = []
    while len(found) < 2 and (literal := _LITERAL_RE.match(text, start)):
        found.append(literal)
        if not text.startswith(" -> ", literal.end()):
            break
        start = literal.end() + len(" -> ")
    return found


def _redact_new_values(text: str) -> str:
    """Hide the value after the arrow in DB_PASS = "old" -> "new". The value before it has its own rule."""
    parts, copied = [], 0
    for match in _NAME_AND_SEPARATOR_RE.finditer(text):
        literals = _literals_at(text, match.end())
        if len(literals) == 2 and match.start() >= copied:
            parts += [text[copied:literals[1].start()], _hide_literal(literals[1][0])]
            copied = literals[1].end()
    return "".join([*parts, text[copied:]])


@dataclass(frozen=True)
class _RecordField:
    start: int
    holds_value: bool
    starts_yaml_item: bool
    literals: list[re.Match[str]]

    def names_secret(self) -> bool:
        names = [_bare(literal[0]) for literal in self.literals]
        return any(names_a_secret(name) and not re.search(r"\s", name) for name in names)


@dataclass
class _YamlList:
    """Lines at one depth that start with a dash. After a line with a plus there, the dashes are plan markers."""

    line: _Line
    opened: int
    marked: float = math.inf


@dataclass(frozen=True)
class _YamlKey:
    line: _Line
    source: int
    items: _YamlList | None
    starts_document: bool = False

    def ends_before(self, line: _Line) -> bool:
        if self.starts_document:
            return not self.line.is_right_of(line)
        return line.is_right_of(self.line) or (self.items is not None and line.is_level_with(self.line))


class _YamlLayout:
    """Where the records of a YAML text end, also in a string with line breaks written as \\n."""

    def __init__(self, text: str) -> None:
        self._keys: list[_YamlKey] = []
        self._at: dict[int, int] = {}
        # A string with lines of its own ends no list around it.
        lists: dict[int, list[_YamlList]] = {}
        for offset, source, code in _source_lines(text):
            open_lists = lists.setdefault(source, [])
            line = _Line.read(code)
            if _YAML_DOCUMENT_RE.match(code, line.start):
                # Further right than a list item the dashes stand in a block of it.
                while open_lists and not line.is_right_of(open_lists[-1].line):
                    open_lists.pop()
                self._keys.append(_YamlKey(line, source, None, starts_document=True))
                continue
            key = _YAML_KEY_RE.match(code, line.start)
            if not key:
                continue
            while open_lists and open_lists[-1].line.is_right_of(line):
                open_lists.pop()
            items = open_lists[-1] if open_lists and open_lists[-1].line.is_level_with(line) else None
            markers = code[line.gutter:line.start].lstrip(" \t|│")
            if markers.endswith("- "):
                if items is None:
                    items = _YamlList(line, len(self._keys))
                    open_lists.append(items)
            else:
                if items and markers.endswith("+ "):
                    items.marked = min(items.marked, len(self._keys))
                items = None
            self._at[offset + line.start + len(key["quote"] or "")] = len(self._keys)
            self._keys.append(_YamlKey(line, source, items))

    def knows(self, place: int) -> bool:
        return place in self._at

    def separates(self, left: int, right: int) -> bool:
        """Say whether the fields at these two places stand in different records. Without proof they do not."""
        first, last = self._at.get(left), self._at.get(right)
        if first is None or last is None:
            return False
        old, new = self._keys[first], self._keys[last]
        if old.source != new.source:
            return bool(old.source and new.source)
        for place in range(first + 1, last + 1):
            near = self._keys[place]
            if near.source != old.source:
                continue  # a line of a string between the two fields
            if near.items and (near.items.opened > first or near.items.marked <= last):
                continue
            if near.ends_before(old.line) and near.ends_before(new.line):
                return True
        return False


def _source_lines(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield the place, the string it stands in and the text of every line. Outside a string that is 0."""
    offset = source = 0
    for line in text.split("\n"):
        copied = 0
        for string in _ESCAPED_LINES_RE.finditer(line):
            parts = _ESCAPED_BREAK_RE.split(string[1])
            if len(parts) == 1:
                continue
            yield offset + copied, 0, line[copied:string.start()]
            source += 1
            copied = string.start(1)
            for part, line_break in zip(parts[::2], [*parts[1::2], ""], strict=True):
                yield offset + copied, source, part
                copied += len(part) + len(line_break)
        yield offset + copied, 0, line[copied:]
        offset += len(line) + 1


def _has_hidden_value(text: str, start: int, end: int) -> bool:
    """Say whether an earlier step hid a value between two fields on one line.

    The same words can stand in a string. So nothing before them may have a quote, a comma or a line break.
    """
    hidden = _HIDDEN_VALUE_RE.search(text, start, end)
    return hidden is not None and _is_outside_strings(text, start, hidden.start())


def _is_outside_strings(text: str, start: int, end: int) -> bool:
    return not re.search(r"[\"',\\\n]", _QUOTED_KEY_RE.sub("", text[start:end]))


def _has_its_own_value(text: str, name: _RecordField, start: int, end: int) -> bool:
    """Say whether the next record starts between these places and the name beside them already has a hidden value."""
    record = _NEXT_RECORD_RE.search(text, start, end)
    if record is None or not _is_outside_strings(text, start, record.start()):
        return False
    if name.start < start:
        return bool(_OWN_VALUE_BEFORE_RE.search(text[max(0, name.start - _MAX_RECORD_GAP):name.start]))
    return bool(_OWN_VALUE_AFTER_RE.match(text, name.literals[-1].end(), name.literals[-1].end() + _MAX_RECORD_GAP))


def _names_beside(
    text: str, fields: list[_RecordField], layout: _YamlLayout, index: int, step: int
) -> list[_RecordField]:
    """Return the name fields next to a value, up to the next value or the end of the record."""
    names: list[_RecordField] = []
    near = index + step
    # The last field whose place is known. A field after it can be words in a string.
    known = fields[index]
    while 0 <= near < len(fields) and not fields[near].holds_value:
        left, right = sorted((fields[near - step], fields[near]), key=lambda item: item.start)
        end = left.literals[-1].end()
        between = "".join(text[end:right.start].split())
        if right.starts_yaml_item or right.start < end or len(between) > _MAX_RECORD_GAP:
            break
        while (outer := _INNER_OBJECT_RE.sub("", between)) != between:
            between = outer
        if re.search(r"[{}]", between):
            break
        if layout.separates(*sorted((known.start, fields[near].start))) or _has_hidden_value(text, end, right.start):
            break
        if _has_its_own_value(text, fields[near], end, right.start):
            break
        names.append(fields[near])
        known = fields[near] if layout.knows(fields[near].start) else known
        near += step
    return names


def _value_start(text: str, match: re.Match[str]) -> int:
    """Return the place after a field name. A value on the next line of a scan stands after its line number."""
    if "\n" not in match[0]:
        return match.end()
    place = match.end()
    here = _YAML_LEAD_RE.match(text, text.rfind("\n", 0, match.start()) + 1)
    while here and here["gutter"]:
        below = _YAML_LEAD_RE.match(text, text.rfind("\n", 0, place) + 1)
        if not below or not below["gutter"]:
            break
        place = below.end()
        rest = _BLANK_LINES_RE.match(text, place)
        if not rest:
            break
        place = rest.end()
    return place


def _without_strings(text: str, strings: re.Pattern[str]) -> str:
    """Put spaces in place of the text in these strings. Every field outside them keeps its place."""
    def blank(match: re.Match[str]) -> str:
        string = match["string"]
        # A value that is already hidden still shows where a record ends.
        return match[0] if _bare(string) == _REDACTED else match["lead"] + re.sub(r"[^\\\"']", " ", string)

    return strings.sub(blank, text)


def _without_comments(text: str, *, mark_strings: bool = False) -> str:
    """Put spaces in place of every comment. Every field outside them keeps its place.

    A string can hold lines with comments of their own. Such a comment ends with the string at the latest.
    One of several lines holds no field, so it is blank and its brackets end no record.
    With marks the other strings are blank too, and a mark stands in place of their quotes.
    """
    def blank(match: re.Match[str]) -> str:
        quote = match["open"] or match["single"] or match["open_lines"] or match["single_lines"]
        if not quote:
            return " " * len(match[0])
        inner = next(text for text in match.group("inner", "text", "double_text", "single_text") if text is not None)
        if mark_strings or "\n" in inner:
            mark = _STRING_MARK * len(quote) if mark_strings else quote
            return f"{match['lead']}{mark}{_TEXT_OF_STRING_RE.sub(lambda part: part[1] or ' ', inner)}{mark}"
        return f"{match['lead']}{quote}{_without_comments(inner)}{quote}"

    return _STRING_OR_COMMENT_RE.sub(blank, text) if mark_strings or "#" in text or "\n" in text else text


def _redact_record_values(text: str, spaced: str | None = None) -> str:
    """Hide the values with a secret name beside them.

    The spaced text has the same places, with spaces and line breaks where the text has \\t and \\n. Both are read.
    """
    written = {text, text if spaced is None else spaced}
    readings = written | {_without_comments(reading) for reading in written}
    if not any(names_a_secret(_bare(literal[0])) for reading in readings
               for match in _RECORD_FIELD_RE.finditer(reading)
               if match[1].lower() != "value" for literal in _literals_at(text, _value_start(reading, match))):
        return text
    layout = _YamlLayout(text if spaced is None else spaced)
    # A note such as "Default value: 3" looks like a field. So the text is read with and without its strings and comments.
    readings |= {_without_strings(reading, strings) for reading in readings for strings in _STRING_RES}
    hidden = sorted({place for reading in readings for place in _secret_values(text, reading, layout)})
    # Words in a note are text of that string. Quotes of their own would end it for every rule after this one.
    notes = {
        mark: [_without_strings(reading, _STRINGS_BY_QUOTE[mark]) for reading in written]
        for mark in {mark for _, _, mark in hidden} & _STRINGS_BY_QUOTE.keys()
    }
    parts, copied = [], 0
    for start, end, mark in hidden:
        # A value inside a value that is already hidden is gone.
        if start >= copied:
            is_in_note = any(reading[start] == " " for reading in notes.get(mark, ()))
            parts += [text[copied:start], _hide_literal(text[start:end], "" if is_in_note else mark)]
            copied = end
    return "".join([*parts, text[copied:]])


def _secret_values(text: str, reading: str, layout: _YamlLayout) -> Iterator[tuple[int, int, str]]:
    """Yield the place of each value with a secret name beside it, and the quote of that name.

    The reading has the same places as the text and says which fields there are. The text says what they hold.
    """
    fields = [
        _RecordField(
            match.start(), match[1].lower() == "value",
            bool(_YAML_ITEM_RE.search(reading, max(0, match.start() - 12), match.start())) and ":" in match[0], literals,
        )
        for match in _RECORD_FIELD_RE.finditer(reading) if (literals := _literals_at(text, _value_start(reading, match)))
    ]
    copied = 0
    for index, item in enumerate(fields):
        if not item.holds_value or item.start < copied:
            continue
        names = _names_beside(reading, fields, layout, index, -1) or _names_beside(reading, fields, layout, index, 1)
        secret = next((name for name in names if name.names_secret()), None)
        if secret is None:
            continue
        quote = re.match(r"\\*[\"']", secret.literals[0][0])
        for literal in item.literals:
            yield literal.start(), literal.end(), quote[0] if quote else '"'
            copied = literal.end()


def _redact_flag_lines(text: str) -> str:
    """Hide the list element on the line after "--password", on the old and the new side of a plan."""
    lines = text.split("\n")
    awaited: set[str] = set()
    # Commented out elements are a list of their own.
    other: set[str] = set()
    was_comment = False
    for index, line in enumerate(lines):
        code = _Line.read(line).code
        if not code.strip():
            continue
        is_comment = code.startswith("#") and not _HIDDEN_ELEMENTS_RE.match(code)
        if is_comment != was_comment:
            awaited, other, was_comment = other, awaited, is_comment
        lead = _ELEMENT_LEAD_RE.match(line)
        literals = _literals_at(line, lead.end()) if lead else []
        if not lead or not literals:
            awaited = set()
            continue
        marker = (lead[0].split() or [""])[-1]
        sides = {"-": ("old",), "+": ("new",)}.get(marker, ("old", "new"))
        pairs = [(literals[0], {"old"}), (literals[1], {"new"})] if len(literals) == 2 else [(literals[0], set(sides))]
        shown, copied = "", 0
        for literal, of_sides in pairs:
            # Another flag is not a value.
            hide = awaited & of_sides and not _OTHER_FLAG_RE.fullmatch(_bare(literal[0]))
            shown += line[copied:literal.start()] + (_hide_literal(literal[0]) if hide else literal[0])
            copied = literal.end()
        lines[index] = shown + line[copied:]
        awaited -= set(sides)
        if len(literals) == 2 and _ELEMENT_END_RE.match(line, literals[1].end()):
            awaited |= {side for literal, of_sides in pairs for side in of_sides if _is_secret_flag(_bare(literal[0]))}
        elif (flag := _LAST_FLAG_RE.search(line if is_comment else _without_comments(line))) and _is_secret_flag(flag[1]):
            awaited |= set(sides)
    return "\n".join(lines)


def _is_secret_flag(element: str) -> bool:
    return bool(re.fullmatch(r"--[\w-]{1,128}", element)) and names_a_secret(element)


def _terraform_paren_prefix(body: str) -> bool:
    if not body.startswith("(") or ")" in body:
        return False
    inner = body[1:].strip()
    if not inner:
        return True
    return bool(
        re.fullmatch(r"known(?:\s+after\s+apply)?", inner, re.IGNORECASE)
        or re.fullmatch(r"sensitive(?:\s+value)?", inner, re.IGNORECASE)
    )


def _generic_secret_label(name: str) -> bool:
    return bool(re.fullmatch(r"(?:password|passwd|secret|token)$", name, re.IGNORECASE))


def _colon_label_tail_is_provider_prose(name: str, line_tail: str, *, quoted: bool) -> bool:
    """Say whether an unquoted colon-labelled tail on one line is provider prose."""
    if quoted or not _generic_secret_label(name):
        return False
    norm = re.sub(r"\s+", " ", line_tail.strip())
    if _PROVIDER_DIAGNOSTIC_PHRASE_RE.match(norm):
        return True
    if re.match(r"The\s", norm):
        return True
    return False


def _secret_value_material(raw: str, *, from_label: bool, name: str = "") -> bool:
    """Say whether a redacted span held a user secret rather than provider diagnostic prose."""
    if not raw.strip() or _bare(raw.strip()) == _REDACTED:
        return False
    quote = re.match(r"\\*[\"']", raw)
    body = _bare(raw) if quote else raw.split("\n", 1)[0].strip()
    if body in _HARMLESS_LITERALS or body == "~":
        return False
    if _YAML_BLOCK_RE.fullmatch(body):
        return False
    if _BOOLEAN_LITERAL_RE.match(body) or (not quote and _TERRAFORM_PLACEHOLDER_RE.match(body)):
        return False
    if _terraform_paren_prefix(body):
        return False
    if body.rstrip(".,;:").lower() in _LABEL_DIAGNOSTIC:
        return False
    if body.isdigit() and len(body) <= 5:
        return False
    if len(body) < 3 and body.isalnum():
        return False
    if any(ch in body for ch in "!@#$%^&*+/\\:=_|-"):
        return True
    if any(ch.isdigit() for ch in body):
        return True
    if not body.islower():
        return True
    if len(body) >= 5:
        return True
    return len(body) >= 3 and bool(name) and names_a_secret(name)


def _hide_value(match: re.Match[str]) -> str:
    if not names_a_secret(match["name"]):
        return match[0]
    from_label = ":" in match["separator"] and "=" not in match["separator"]
    quote = re.match(r"\\*[\"']", match["value"])
    body = _bare(match["value"]) if quote else match["value"].split("\n", 1)[0].strip()
    line_end = match.string.find("\n", match.start("value"))
    if line_end == -1:
        line_end = len(match.string)
    line_tail = match.string[match.start("value") : line_end]
    if from_label and _colon_label_tail_is_provider_prose(
        match["name"], line_tail, quoted=bool(quote)
    ):
        return match[0]
    if not quote and (_TERRAFORM_PLACEHOLDER_RE.match(body) or _terraform_paren_prefix(body)):
        return match[0]
    if _secret_value_material(match["value"], from_label=from_label, name=match["name"]):
        _note_repeat_literal(match["value"], from_label=from_label, name=match["name"])
    quote = re.match(r"\\*[\"']", match["value"])
    mark = quote[0] if quote else ""
    return f"{match['name']}{match['separator']}{mark}{_REDACTED}{mark}"


@contextmanager
def _collecting_repeat_literals() -> Iterator[set[str]]:
    found: set[str] = set()
    token = _repeat_literals.set(found)
    try:
        yield found
    finally:
        _repeat_literals.reset(token)


def _literal_for_repeat_redaction(raw: str, *, from_label: bool, name: str = "") -> str | None:
    """Return a named secret value that may appear again without its label elsewhere in the same output."""
    if not _secret_value_material(raw, from_label=from_label, name=name):
        return None
    quote = re.match(r"\\*[\"']", raw)
    body = _bare(raw) if quote else raw.split("\n", 1)[0].strip()
    if body.startswith(("Bearer ", "Basic ")):
        body = body.split(None, 1)[-1].strip()
    if body.startswith("(") and ")" not in body and not _terraform_paren_prefix(body):
        body = body[1:]
    return body or None


def _note_repeat_literal(raw: str, *, from_label: bool = False, name: str = "") -> None:
    found = _repeat_literals.get()
    if found is None or len(found) >= _MAX_REPEAT_LITERALS:
        return
    if literal := _literal_for_repeat_redaction(raw, from_label=from_label, name=name):
        found.add(literal)


def _replace_repeat_literal(text: str, literal: str) -> str:
    if literal.isalpha() and literal.islower() and len(literal) <= 8:
        text = re.sub(
            rf"/{re.escape(literal)}(?=/|[\s\"',;)\]}}?#&.:]|$)",
            f"/{_REDACTED}",
            text,
        )
        return re.sub(
            rf"(?<![A-Za-z0-9./]){re.escape(literal)}(?![A-Za-z0-9])", _REDACTED, text
        )
    return text.replace(literal, _REDACTED)


def _redact_repeat_literals(text: str, literals: frozenset[str]) -> str:
    """Hide literal values that named rules already exposed once in the same output."""
    if not literals:
        return text
    ordered = sorted(literals, key=len, reverse=True)
    for literal in ordered[:_MAX_REPEAT_LITERALS]:
        if literal in text:
            text = _replace_repeat_literal(text, literal)
    return text


def sanitize_captured_output(value: str) -> str:
    """Redact secrets in full captured output before error text is chosen or lines are cut."""
    with _collecting_repeat_literals() as found:
        text = _redact_cut_names(redact_named_secrets(redact_split_secrets(value)))
        text = redact_text(_CUT_URI_PASSWORD_RE.sub(_redact_uri_password_cut, text))
    return _redact_repeat_literals(text, frozenset(found))


def redact_named_secrets(text: str) -> str:
    """Redact the values that the name before them gives away, and passwords in any URI."""
    text = _NAMED_SECRET_RE.sub(_hide_value, text)
    text = _SECRET_FLAG_RE.sub(_hide_value, text)
    return _URI_PASSWORD_RE.sub(_redact_uri_password, text)


def _redact_cut_names(text: str) -> str:
    return _CUT_SECRET_FLAG_RE.sub(_hide_value, _CUT_NAMED_SECRET_RE.sub(_hide_value, text))


def _redact_evidence(value: str) -> str:
    """Apply every rule to failure text. Plan text has its own redactor, which knows its layout."""
    return redact_each_side(value, _redact_failure)


def _redact_failure(value: str) -> str:
    return sanitize_captured_output(value)


def redact_output_text(value: str) -> str:
    """Apply every rule to output of many lines, such as a security scan with code in it.

    Each line is read alone, so a quote or a label without its end does not hide the lines after it.
    """
    with _collecting_repeat_literals() as found:
        lines = redact_split_secrets(value).split("\n")
        text = "\n".join(redact_text(_redact_cut_names(redact_named_secrets(line))) for line in lines)
        text = _CUT_URI_PASSWORD_RE.sub(_redact_uri_password_cut, text)
    return _redact_repeat_literals(text, frozenset(found))


def _json_string_bytes(value: str) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def _bound_text(value: str, *, max_chars: int) -> str:
    candidate = value[:max_chars]
    truncated = len(candidate) < len(value)
    suffix = _TRUNCATED if truncated else ""
    if suffix:
        candidate = candidate[: max(0, max_chars - len(suffix))] + suffix
    if _json_string_bytes(candidate) <= MAX_TERMINAL_EVIDENCE_TEXT_JSON_BYTES:
        return candidate
    low = 0
    high = len(candidate)
    while low < high:
        middle = (low + high + 1) // 2
        bounded = candidate[:middle] + _TRUNCATED
        if _json_string_bytes(bounded) <= MAX_TERMINAL_EVIDENCE_TEXT_JSON_BYTES:
            low = middle
        else:
            high = middle - 1
    return candidate[:low] + _TRUNCATED


def _bounded_key(value: object) -> str:
    redacted = _redact_evidence(str(value))
    return _bound_text(redacted, max_chars=MAX_TERMINAL_EVIDENCE_KEY_CHARS)


def _redact_and_bound(value: object, *, depth: int) -> object:
    if depth >= MAX_TERMINAL_EVIDENCE_DEPTH:
        return _TRUNCATED
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if _MIN_INTEGER <= value <= _MAX_INTEGER else _TRUNCATED
    if isinstance(value, float):
        return value if math.isfinite(value) else _TRUNCATED
    if isinstance(value, str):
        return _bound_text(
            _redact_evidence(value), max_chars=MAX_TERMINAL_EVIDENCE_TEXT_CHARS
        )
    if isinstance(value, Mapping):
        bounded: dict[str, object] = {}
        for raw_key, raw_value in islice(
            value.items(), MAX_TERMINAL_EVIDENCE_FIELDS
        ):
            key = _bounded_key(raw_key)
            if key in bounded:
                continue
            bounded[key] = _redact_and_bound(raw_value, depth=depth + 1)
        return bounded
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [
            _redact_and_bound(item, depth=depth + 1)
            for item in value[:MAX_TERMINAL_EVIDENCE_ITEMS]
        ]
    return _bound_text(
        _redact_evidence(str(value)), max_chars=MAX_TERMINAL_EVIDENCE_TEXT_CHARS
    )


def redact_and_bound_terminal_evidence(value: object) -> object:
    """Return JSON-safe terminal evidence with secrets, fields, and counts bounded.

    Raw engine output and command artifacts remain available at their S3 pointers.
    Only this compact representation is eligible for manifests, registry outcomes,
    Step Functions state, or PR rendering.
    """

    return _redact_and_bound(value, depth=0)
