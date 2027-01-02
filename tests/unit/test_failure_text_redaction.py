# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The plain error text of a failed run stays safe when no error details could be read.

A failed check on a secret names the case and never prints the text itself.
"""
from __future__ import annotations

import json
import time

import pytest

from src.core.terminal_evidence import (
    MAX_TERMINAL_EVIDENCE_TEXT_CHARS,
    MAX_TERMINAL_EVIDENCE_TEXT_JSON_BYTES,
    redact_and_bound_terminal_evidence,
)
from src.domain.engine.failure_details import parse_failure_details
from src.domain.engine.result import parse_result
from src.domain.formatters.artifacts import folder_comment, mutation_terminal_comment, pipeline_failure_comment
from src.platform.aws import run_registry
from src.services.render import registry_update
from src.services.run_folder import collect
from tests.unit.test_outcome_evidence import _Folder
from src.platform.aws.run_registry import list_folder_records
from tests.unit.test_outcome_evidence import _RUN
from tests.unit.test_plan_summary import registry  # noqa: F401

_VALUE = "".join(("Qz7k", "W9pL", "3mTn", "V5xR"))
_KEY_BODY = "".join(("MIIE", "Qz7k", "W9pL", "3mTn", "V5xR", "b8Hd"))
_KEY_END = "-----END RSA PRIVATE KEY-----"
_SECRETS = {
    "uri": f"postgres://admin:{_VALUE}@db.internal/app",
    "uri-no-user": f"redis://:{_VALUE}@cache/0",
    "prefixed": f"DB_PASSWORD={_VALUE}",
    "prefixed-quoted": f'TF_VAR_api_token = "{_VALUE} {_VALUE}"',
    "json": f'{{"db_password": "{_VALUE} {_VALUE}", "port": 5432}}',
    "json-escaped": '{\\"clientSecret\\":\\"' + _VALUE + " " + _VALUE + '\\",\\"port\\":1}',
    "flag": f"run --db-password {_VALUE} --verbose",
    "key": f"-----BEGIN RSA PRIVATE KEY-----\n{_KEY_BODY}\n{_KEY_BODY}\n{_KEY_END}",
}
_each_secret = pytest.mark.parametrize("secret", _SECRETS.values(), ids=_SECRETS)
_FAILED_CHILD = "RunFoldersSequential"


def _check_hidden(*texts: object, case: object = "") -> None:
    """Fail without a traceback. A plain assert would print the secret that it found."""
    shown = " ".join(text if isinstance(text, str) else json.dumps(text) for text in texts)
    if any(_VALUE[start:start + 4] in shown for start in range(0, len(_VALUE), 4)):
        pytest.fail(f"part of a secret is visible {case}", pytrace=False)


def _safe(text: object) -> str:
    safe = redact_and_bound_terminal_evidence(text)
    assert isinstance(safe, str)
    return safe


def _comments(action: str, row: dict) -> str:
    """Every comment that can show the error of this folder."""
    outcome = {"succeeded": False, **row["outcome"], "folder": "infra/a", "account_id": "123456789012", "status": row["status"]}
    stopped = pipeline_failure_comment(
        action=action, failed_step=_FAILED_CHILD, failure_label=_FAILED_CHILD, folders=["infra/a"], rows=[row],
        reason=None, console_url=None,
    )
    if action == "plan":
        return stopped + folder_comment("infra/a", outcome, {}, action="plan")
    return stopped + mutation_terminal_comment(
        action=action, folder="infra/a", account_id="123456789012", commit_hash="a" * 40, succeeded=False,
        pinned_plan_artifact="", console_url=None, codebuild_url=None, codebuild_account_id=None, plan_show_text=None,
        plan_show_pointer=None, error=row["outcome"]["error"], apply_result=row.get("apply_result"),
    )


@_each_secret
@pytest.mark.parametrize(("action", "outputs"), [
    ("apply", {"apply.out": "a_b.x: Creating...\na_b.y: Creating...\na_b.y: Creation complete after 1s [id=y]\n"}),
    ("plan", {"init.out": "ok\n"}),
], ids=["partial-apply", "plan"])
def test_a_failure_without_details_hides_its_secrets_everywhere(
    monkeypatch, registry, action, outputs, secret,  # noqa: F811
):
    folder = _Folder(monkeypatch, registry, action, outputs)
    step = {"step_name": "step-0", "status": "failed", "exit_code": 1, "duration_seconds": 1.0,
            "output": f"connect failed on main.tf line 19 with {secret}\n"}
    marker = {"trigger_id": folder.exec_id, "status": "failed", "steps": [step]}
    for done in (marker, {**marker, "error": step["output"]}):
        result = parse_result(done, folder.exec_id)
        summary, row = folder.collect(error=result.error)
        stored_row = list_folder_records(_RUN)[0]
        _check_hidden(result.error, summary, row, stored_row, _comments(action, row))
        assert "failure_details" not in row
        assert row["status"] == "failed" and summary["succeeded"] is False
        if action == "apply":
            assert row["apply_result"]["completed"] == {"create": 1, "update": 0, "delete": 0}
        if secret != _SECRETS["key"]:  # the marker error is the last line, and a key has several
            assert "connect failed on main.tf line 19" in row["outcome"]["error"]


@_each_secret
def test_a_comment_hides_the_secrets_of_an_old_row(secret):
    cut = f"failed with {secret}"
    for text in (f"failed with {secret}", cut[:cut.index(_VALUE[:4]) + 10] + "..."):
        row = {"folder": "infra/a", "status": "failed", "outcome": {"error": text}}
        _check_hidden(_comments("apply", row), _comments("plan", row))


@_each_secret
def test_a_failed_plan_child_hides_the_error_it_takes_from_its_row(monkeypatch, secret):
    """The child reaches the outer run as a bare failure. The render step joins the recorded error."""
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    cut = f"failed on main.tf line 3 with {secret}"
    for text in (cut, cut[:cut.index(_VALUE[:4]) + 10] + "..."):
        row = {"folder": "infra/a", "execution_id": "e", "attempt": 0, "status": "failed", "outcome": {"error": text}}
        monkeypatch.setattr(run_registry, "get_folder_record", lambda *_, row=row: row)
        outcome = {
            "folder": "infra/a", "account_id": "123456789012", "execution_id": "e", "attempt": 0,
            "status": "infrastructure_error", "succeeded": False, "error": "nested execution failed",
        }
        registry_update._load_folder_evidence({"run_id": "r"}, [outcome], "plan")
        comment = folder_comment("infra/a", outcome, {}, action="plan")
        _check_hidden(comment)
        assert "failed on main.tf line 3" in comment and "nested execution failed" not in comment
        assert outcome["status"] == "infrastructure_error" and outcome["succeeded"] is False


@_each_secret
def test_no_cut_position_shows_part_of_a_secret(secret):
    for padding in range(MAX_TERMINAL_EVIDENCE_TEXT_CHARS + 4):
        text = "x" * padding + " " + secret + " refused"
        once = _safe(text)
        again = _safe(once)
        _check_hidden(once, again, case=padding)
        for safe in (once, again):
            assert len(safe) <= MAX_TERMINAL_EVIDENCE_TEXT_CHARS
            assert len(json.dumps(safe).encode()) <= MAX_TERMINAL_EVIDENCE_TEXT_JSON_BYTES
        assert _safe(again) == again


@_each_secret
@pytest.mark.parametrize("mark", ["", "..."])
def test_a_secret_that_lost_its_end_is_hidden(secret, mark):
    start, end = secret.index(_VALUE[:4]), secret.rindex(_VALUE[-4:]) + 4
    for stop in range(start + 4, end + 1):
        _check_hidden(_safe(f"refused {secret[:stop]}{mark}"), case=stop - start)


def test_a_key_is_hidden_before_its_lines_are_split(monkeypatch):
    whole = "\n".join(("sent", "-----BEGIN RSA PRIVATE KEY-----", _KEY_BODY, "", _KEY_BODY, _KEY_END))
    for output in (whole, whole.removesuffix(_KEY_END)):
        marker = {"trigger_id": "e", "status": "failed", "steps": [{
            "step_name": "step-0", "status": "failed", "exit_code": 1, "duration_seconds": 1.0, "output": output,
        }]}
        monkeypatch.setattr(collect, "get_bounded_json", lambda *_, marker=marker: marker)
        error = parse_result(marker, "e").error
        _check_hidden(error, collect._step_failure_evidence("s3://done/e/done"))
        assert error == "step failed with exit code 1"
        _check_hidden(parse_failure_details(f"Error: refused\n\n{output}"))


@pytest.mark.parametrize("text", [
    "Error: Unsupported argument on main.tf line 19, in resource",
    "secrets.tf:12 and modules/token/main.tf:7 are not valid",
    "done marker deadline exceeded after 3600 seconds",
    "dial tcp: connect to https://registry.internal:8443",
    "GET https://registry.internal:8443/v1: connection refused",
    "api error ExpiredToken: The security token included in the request is expired",
    "api error InvalidClientTokenId: The security token included in the request is invalid",
    "not authorized to perform: secretsmanager:GetSecretValue on resource x",
    "cached credentials: ExpiredToken",
    "a key must start with -----BEGIN PRIVATE KEY----- on main.tf line 3",
    "token_ttl=300 is too long",
])
def test_ordinary_guidance_is_kept(text):
    assert _safe(text) == text


@pytest.mark.parametrize("code", ["ExpiredToken", "ExpiredTokenException"])
def test_an_expired_credential_is_still_recognized(code):
    for error in (f"api error {code}: {_SECRETS['prefixed']}", f"refresh cached credentials: {code}: try again"):
        result = parse_result({"trigger_id": "e", "status": "failed", "steps": [], "error": error}, "e")
        _check_hidden(result.error)
        assert result.credential_expired is True


@pytest.mark.parametrize("piece", [
    'password=\\"', 'password="', "password='", "-----BEGIN PRIVATE KEY-----", "a://b:", "token=" + "\\" * 9, "token-",
])
def test_long_hostile_text_does_not_stall_the_redactor(piece):
    started = time.process_time()
    _safe(piece * (60_000 // len(piece)))
    assert time.process_time() - started < 5
