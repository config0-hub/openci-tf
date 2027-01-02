# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Failure diagnostics name missing artifacts and platform errors without leaking tool stdout."""
from __future__ import annotations

import copy
import json

import pytest

from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.manifest import _canonical_manifest_digest
from src.domain.formatters.artifacts import folder_comment
from src.platform.aws.run_registry import get_folder_record, list_folder_records
from src.services.run_folder import collect, write_failure_manifest
from tests.unit.test_failure_text_redaction import _SECRETS, _check_hidden
from tests.unit.test_outcome_evidence import _Folder
from tests.unit.test_plan_summary import registry  # noqa: F401

_PRIVATE = "aws_x.private_a"
_RUN = "1800000000500.782994e3"


@pytest.fixture
def folder(monkeypatch, registry):  # noqa: F811
    """One plan folder. Collect and the failure writer store their manifest in ``folder.stored``."""
    one = _Folder(monkeypatch, registry, "plan", {"init.out": "ok\n", "validate.out": "ok\n"})
    one.stored = []
    for module in (collect, write_failure_manifest):
        monkeypatch.setattr(module, "put_json_create_only", lambda _bucket, _key, body: one.stored.append(body))
    return one


def _registry_row() -> dict:
    rows = list_folder_records(_RUN)
    assert rows
    return rows[0]


def _stop_collect(monkeypatch, folder, output: str) -> None:
    """The process succeeds without its plan file. Collect raises, and the state machine records why."""
    step = {"step_name": "step-0", "status": "succeeded", "exit_code": 0, "duration_seconds": 1.0, "output": output}
    marker = {"trigger_id": folder.exec_id, "status": "succeeded", "steps": [step]}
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
    row = _registry_row()
    error = row["outcome"]["error"]
    assert "expected artifact missing: tf/plan.out" in error
    assert _PRIVATE not in error and _PRIVATE not in json.dumps(row)
    manifest = folder.stored[-1]
    reason = str(manifest.get("failure_reason") or "")
    assert "expected artifact missing: tf/plan.out" in reason
    assert _PRIVATE not in reason
    outcome = {"succeeded": False, "account_id": "123456789012", "status": "failed", **row["outcome"]}
    comment = folder_comment(folder.folder, outcome, {}, action="plan")
    assert "expected artifact missing" in comment or "tf/plan.out" in comment
    assert _PRIVATE not in comment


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
    "done marker trigger_id mismatch", "expected artifact missing: init.out",
    "action apply not allowed in read lane; allowed actions: drift, plan",
    "Saved plan denied by repository rules.", "Saved plan checks failed.",
])
def test_a_reason_that_openci_tf_wrote_stays_visible_in_the_record(monkeypatch, folder, reason):
    folder.collect(error=reason)
    assert _registry_row()["outcome"]["error"] == reason
    assert folder.stored[-1].get("failure_reason") == reason


def test_the_digest_is_checked_on_the_stored_manifest(monkeypatch, folder):
    """An old manifest holds a secret. Its own digest must pass before the answer is changed."""
    folder.collect(error="step failed with exit code 1")
    manifest = folder.stored[-1]
    manifest["failure_reason"] = f"failed with {_SECRETS['uri']}"
    assert _canonical_manifest_digest(manifest) != manifest["manifest_sha256"]
    manifest["manifest_sha256"] = _canonical_manifest_digest(manifest)
    row = get_folder_record(_RUN, folder.folder) or {}
    folder.stored[-1] = manifest
    row = dict(row, manifest_sha256=manifest["manifest_sha256"])
    monkeypatch.setattr(
        "src.platform.aws.run_registry.get_folder_record", lambda *_: row,
    )
    body = copy.deepcopy(manifest)
    body["failure_reason"] = redact_and_bound_terminal_evidence(body["failure_reason"])
    _check_hidden(body)
    assert body["manifest_sha256"] == manifest["manifest_sha256"]
    assert _canonical_manifest_digest(body) != body["manifest_sha256"]
    kept = {key: value for key, value in manifest.items() if key != "failure_reason"}
    assert {key: value for key, value in body.items() if key != "failure_reason"} == kept