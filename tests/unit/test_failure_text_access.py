# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A caller without the text artifact class never receives a line that the tool printed."""
from __future__ import annotations

import copy
import json

import pytest

from src.domain.engine.manifest import _canonical_manifest_digest
from src.domain.engine.result import parse_result
from src.domain.run.folder_id import encode_folder_id
from src.services.api import handler as api
from src.services.run_folder import collect, write_failure_manifest
from tests.unit.test_failure_text_redaction import _SECRETS, _check_hidden
from tests.unit.test_outcome_evidence import _RUN, _Folder
from tests.unit.test_plan_summary import _ROLE, _api_row, registry  # noqa: F401

_PRIVATE = "aws_x.private_a"
_WITHHELD = "The folder failed. Your access does not include the error text."
_LIMITED = ("manifest",)


@pytest.fixture
def folder(monkeypatch, registry):  # noqa: F811
    """One plan folder. Collect and the failure writer store their manifest in ``folder.stored``."""
    one = _Folder(monkeypatch, registry, "plan", {"init.out": "ok\n", "validate.out": "ok\n"})
    one.stored = []
    for module in (collect, write_failure_manifest):
        monkeypatch.setattr(module, "put_json_create_only", lambda _bucket, _key, body: one.stored.append(body))
    return one


def _marker(folder, status: str, exit_code: int, output: str) -> dict:
    step = {"step_name": "step-0", "status": status, "exit_code": exit_code, "duration_seconds": 1.0, "output": output}
    return {"trigger_id": folder.exec_id, "status": status, "steps": [step]}


def _manifest(monkeypatch, folder, *, classes=("manifest", "text")) -> tuple[int, dict]:
    monkeypatch.setenv("API_CALLER_POLICY_JSON", json.dumps({_ROLE: {
        "trigger_ids": ["trigger-1"], "actions": ["plan"], "artifact_classes": list(classes), "binary_plan": False,
    }}))
    monkeypatch.setattr(api, "get_run", lambda _run: {**folder.run, "commit_hash": "a" * 40})
    monkeypatch.setattr(api, "get_bounded_json", lambda *_: copy.deepcopy(folder.stored[-1]))
    response = api.handler({
        "routeKey": "GET /runs/{run_id}/folders/{folder}/manifest",
        "pathParameters": {"run_id": _RUN, "folder": encode_folder_id(folder.folder)},
        "requestContext": {"authorizer": {"iam": {"userArn": _ROLE}}},
    }, None)
    return response["statusCode"], json.loads(response["body"])


def _stop_collect(monkeypatch, folder, output: str) -> None:
    """The process succeeds without its plan file. Collect raises, and the state machine records why."""
    marker = _marker(folder, "succeeded", 0, output)
    monkeypatch.setattr(collect, "get_bounded_json", lambda *_: marker)
    with pytest.raises(ValueError, match="expected artifact missing: tf/plan.out") as raised:
        folder.collect()
    cause = json.dumps({"errorMessage": str(raised.value), "errorType": "ValueError", "requestId": "r", "stackTrace": []})
    write_failure_manifest.handler({
        "rules_commit": None, "rules_tree": None, "run_id": _RUN, "folder": folder.folder, "action": "plan",
        "account_id": "123456789012", "repo_name": "org/repo", "commit_hash": "a" * 40, "step_index": 1,
        "probe": {"exec_id": folder.exec_id, "attempt": 0, "submitted_at": 1_700_000_000.0, "succeeded": True,
                  "error": None},
        "error": {"Error": "ValueError", "Cause": cause},
    }, None)


def test_a_missing_plan_file_is_named_without_the_output_of_the_step(monkeypatch, folder):
    _stop_collect(monkeypatch, folder, f"{_PRIVATE}: Refreshing state...\n")
    reason = "expected artifact missing: tf/plan.out; step step-0 exit_code 0"
    full, limited = _api_row(monkeypatch), _api_row(monkeypatch, classes=_LIMITED)
    assert _PRIVATE in full["outcome"]["error"] and reason in full["outcome"]["error"]
    assert limited["outcome"] == {**full["outcome"], "error": reason}
    assert limited["status"] == "failed" and _PRIVATE not in json.dumps(limited)
    assert _PRIVATE in _manifest(monkeypatch, folder)[1]["failure_reason"]
    status, manifest = _manifest(monkeypatch, folder, classes=_LIMITED)
    assert status == 200 and manifest["failure_reason"] == reason and _PRIVATE not in json.dumps(manifest)


@pytest.mark.parametrize("output", [
    f"Error: Cycle: {_PRIVATE}, aws_x.private_b\n",
    f"step failed with exit code 1 in {_PRIVATE}\n",
    f"terraform failed on {_PRIVATE}\n",
])
def test_the_error_line_of_a_failed_tool_needs_text_access(monkeypatch, folder, output):
    folder.collect(error=parse_result(_marker(folder, "failed", 1, output), folder.exec_id).error)
    full = _api_row(monkeypatch)["outcome"]
    assert _PRIVATE in full["error"]
    assert _PRIVATE in _manifest(monkeypatch, folder)[1]["failure_reason"]
    limited = _api_row(monkeypatch, classes=_LIMITED)
    assert limited["status"] == "failed" and limited["outcome"] == {**full, "error": _WITHHELD}
    status, manifest = _manifest(monkeypatch, folder, classes=_LIMITED)
    assert status == 200 and manifest["failure_reason"] == _WITHHELD
    assert "private_" not in json.dumps([limited, manifest])


@pytest.mark.parametrize("reason", [
    "execution failed", "engine execution failed", "nested execution failed", "infrastructure error",
    "missing map outcome", "malformed child execution output", "inner execution returned invalid output",
    "step failed with exit code 1", "execution timed out at 3600 seconds", "sops_key_expired",
    "codebuild_timed_out_without_result", "credential expired before retry",
    f"done marker deadline exceeded for {_RUN}.d6f1589f8762.0", "malformed done marker step exit_code",
    "malformed done marker step_name", "malformed done marker step contains unknown fields",
    "done marker must be an object", "done marker step count does not match engine contract",
    "engine init handler failed", "engine acknowledgement unavailable", "malformed engine acknowledgement",
    "engine acknowledgement missing status or trigger_id", "codebuild state machine start missing executionArn",
    "done marker trigger_id mismatch", "expected artifact missing: init.out", "action apply not allowed in read lane; allowed actions: drift, plan",
    "Saved plan denied by repository rules.", "Saved plan checks failed.",
])
def test_a_reason_that_openci_tf_wrote_stays_visible(monkeypatch, folder, reason):
    folder.collect(error=reason)
    assert _api_row(monkeypatch, classes=_LIMITED)["outcome"]["error"] == reason
    assert _manifest(monkeypatch, folder, classes=_LIMITED)[1]["failure_reason"] == reason


@pytest.mark.parametrize(("stored", "shown"), [
    ('{"errorMessage": "malformed done marker", "errorType": "MalformedResultError", "stackTrace": ["private_a', "malformed done marker"),
    ('{"errorMessage": "engine init handler failed", "errorType": "EngineAckError", "requestId": "r"', "engine init handler failed"),
    ('{"errorMessage": "expected artifact missing: init.out", "errorType": "ValueError", "stackTrace": ["private_a', "expected artifact missing: init.out"),
    ("expected artifact missing: init.out private_a", _WITHHELD),
    ('{"errorMessage": "private_a", "errorType": "ValueError"}', _WITHHELD),
    (f"expected artifact missing: {_PRIVATE}; step step-0 exit_code 0, output tail: x", _WITHHELD),
    ("expected artifact missing: init.out; done marker s3://private_a/e/done has no step evidence",
     "expected artifact missing: init.out"),
    ("step failed with exit code 1\nprivate_a", _WITHHELD),
    ("done marker deadline exceeded for aws_x.private_a", _WITHHELD),
    ({"Cause": "private_a"}, _WITHHELD),
    (None, _WITHHELD),
])
def test_an_old_row_gives_only_what_is_known_to_be_safe(monkeypatch, stored, shown):
    row = {"folder": "infra/a", "account_id": "123456789012", "status": "failed", "outcome": {"succeeded": False, "error": stored}}
    monkeypatch.setattr(api, "list_folder_records", lambda _run: [row])
    limited = _api_row(monkeypatch, classes=_LIMITED)
    assert limited["outcome"] == {"succeeded": False, "error": shown} and "private_" not in json.dumps(limited)
    assert _api_row(monkeypatch)["outcome"]["error"] == stored


@pytest.mark.parametrize(("folder", "account", "shown"), [
    ("config", "", "unknown folder: infra/x"),
    ("config", "123456789012", _WITHHELD),
    ("infra/a", "", _WITHHELD),
])
def test_why_resolution_stopped_stays_visible(monkeypatch, folder, account, shown):
    """No tool ran, so the reason holds no output. A real folder can be named config too."""
    row = {"folder": folder, "account_id": account, "status": "infrastructure_error", "outcome": {"error": "unknown folder: infra/x"}}
    monkeypatch.setattr(api, "list_folder_records", lambda _run: [row])
    assert _api_row(monkeypatch, classes=_LIMITED)["outcome"]["error"] == shown


def test_a_succeeded_row_gets_no_reason(monkeypatch):
    row = {"folder": "infra/a", "status": "succeeded", "outcome": {"succeeded": True}}
    monkeypatch.setattr(api, "list_folder_records", lambda _run: [row])
    assert _api_row(monkeypatch, classes=_LIMITED)["outcome"] == {"succeeded": True}


@pytest.mark.parametrize("classes", [_LIMITED, ("manifest", "text")])
def test_the_digest_is_checked_on_the_stored_manifest(monkeypatch, folder, classes):
    """An old manifest holds a secret. Its own digest must pass before the answer is changed."""
    folder.collect(error="step failed with exit code 1")
    manifest = folder.stored[-1]
    manifest["failure_reason"] = f"failed with {_SECRETS['uri']}"
    status, body = _manifest(monkeypatch, folder, classes=classes)
    assert status == 404 and "failure_reason" not in body

    manifest["manifest_sha256"] = _canonical_manifest_digest(manifest)
    row = {**api.get_folder_record(_RUN, folder.folder), "manifest_sha256": manifest["manifest_sha256"]}
    monkeypatch.setattr(api, "get_folder_record", lambda *_: row)
    status, body = _manifest(monkeypatch, folder, classes=classes)
    _check_hidden(body)
    assert status == 200 and body["manifest_sha256"] == manifest["manifest_sha256"]
    assert _canonical_manifest_digest(body) != body["manifest_sha256"]
    kept = {key: value for key, value in manifest.items() if key != "failure_reason"}
    assert {key: value for key, value in body.items() if key != "failure_reason"} == kept
