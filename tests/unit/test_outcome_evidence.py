# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What an apply really did and why a run failed, from real output to the registry and the API."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import requests
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError

from src.core.errors import ConfigResolutionError
from src.domain.engine.apply_result import parse_apply_result
from src.domain.engine.artifact_limits import MAX_RESOURCE_CHANGES_BYTES
from src.domain.engine.execution_id import compose_execution_id
from src.domain.engine.failure_details import parse_failure_details
from src.platform.aws import run_registry
from src.services.resolve import validate_and_resolve as resolve
from src.services.run_folder import collect
from tests.unit.test_plan_summary import _api_row, registry  # noqa: F401

_TEXT = Path(__file__).parents[1] / "fixtures/apply_text"
_TOOLS = ("terraform", "tofu")
_RUN = "1800000000500.782994e3"
_BOOM = 'terraform_data.boom["a b"]'


def _text(name: str) -> str:
    return (_TEXT / f"{name}.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("tool", _TOOLS)
def test_real_apply_and_destroy_totals(tool):
    applied = parse_apply_result(_text(f"{tool}-apply-mixed"))
    assert applied["totals"] == {"add": 1, "change": 1, "destroy": 1}
    assert applied["completed"] == {"create": 1, "update": 1, "delete": 1}
    destroyed = parse_apply_result(_text(f"{tool}-apply-destroy"))
    assert destroyed["totals"] == {"add": 0, "change": 0, "destroy": 4}
    assert destroyed["completed"]["delete"] == len(destroyed["operations"]) == 4


@pytest.mark.parametrize("tool", _TOOLS)
def test_real_partial_apply_ignores_what_a_provisioner_prints(tool):
    """The provisioner prints a fake completion and fake totals of 9."""
    result = parse_apply_result(_text(f"{tool}-apply-fail"))
    assert "totals" not in result
    assert result["completed"] == {"create": 1, "update": 1, "delete": 1}
    assert result["operations"][0] == {"address": _BOOM, "action": "create", "status": "failed"}
    assert "fake" not in json.dumps(result)


def test_stopped_output_is_uncertain_and_empty_output_is_unknown():
    text = "\nWarning: Deprecated Parameter\n\na_b.x: Creating...\na_b.y: Destroying... [id=i-1]\na_b.y: Destruction complete after 1s\n"
    assert parse_apply_result(text) == {
        "completed": {"create": 0, "update": 0, "delete": 1},
        "operations": [
            {"address": "a_b.x", "action": "create", "status": "uncertain"},
            {"address": "a_b.y", "action": "delete", "status": "completed"},
        ],
    }
    assert parse_apply_result("") is None
    assert parse_apply_result("Acquiring state lock. This may take a few moments...\n") is None


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_stale_plan_started_nothing(tool):
    assert parse_apply_result(_text(f"{tool}-apply-stale")) == {
        "completed": {"create": 0, "update": 0, "delete": 0}, "operations": [],
    }


def test_imported_and_forgotten_totals_and_outputs():
    line = "Apply complete! Resources: 2 imported, 1 added, 0 changed, 3 destroyed, 1 forgotten."
    assert parse_apply_result(f"{line}\n\nOutputs:\n\n{line}")["totals"] == {"add": 1, "change": 0, "destroy": 3}
    assert "totals" not in (parse_apply_result(f"a_b.c: Creating...\n{line}\n{line}") or {})


def test_long_lists_keep_exact_counts_and_show_failures_first():
    lines = [f"a_b.c[{index}]: Creation complete after 1s [id=x]" for index in range(300)]
    text = "\n".join([*lines, "a_b.bad: Creating...", "", "Error: denied", "", "  with a_b.bad,"])
    result = parse_apply_result(text)
    assert result["completed"]["create"] == 300 and result["operations_truncated"] is True
    assert result["operations"][0]["address"] == "a_b.bad"
    assert len(json.dumps(result["operations"], separators=(",", ":"))) <= MAX_RESOURCE_CHANGES_BYTES


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize(("name", "summary", "file", "line"), [
    # Both tools print a general error first. The one that names a file is more useful.
    ("init-bad", "Unclosed configuration block", "bad.tf", 1),
    ("validate-bad", "Unsupported argument", "bad.tf", 2),
    ("apply-fail", "local-exec provisioner error", "main.tf", 19),
])
def test_real_errors_name_the_place(tool, name, summary, file, line):
    details = parse_failure_details(_text(f"{tool}-{name}"))
    assert (details["summary"], details["file"], details["line"]) == (summary, file, line)
    assert details["error_count"] == {("init-bad", "terraform"): 4, ("init-bad", "tofu"): 2}.get((name, tool), 1)
    if name == "apply-fail":
        assert details["address"] == _BOOM
        assert "detail" not in details  # it repeats the command and its output
    assert parse_failure_details(_text(f"{tool}-apply-mixed")) is None


def test_error_without_a_place_and_secrets_in_errors():
    stale = parse_failure_details(_text("tofu-apply-stale"))
    assert stale["summary"] == "Saved plan is stale" and "no longer be applied" in stale["detail"]
    assert not {"file", "line", "address"} & stale.keys()
    text = 'Error: login failed for DB_PASSWORD=aabb\n\n  on <value for var.x> line 1:\n  1: "ccdd"\n\napi_key: eeff was refused\n'
    details = parse_failure_details(text)
    assert not {"file", "line"} & details.keys()
    assert not [secret for secret in ("aabb", "ccdd", "eeff") if secret in json.dumps(details)]


class _Folder:
    """Collect one finished folder. Only S3 and DynamoDB are fakes."""

    def __init__(self, monkeypatch, registry, action: str, outputs: dict[str, str],  # noqa: F811
                 folder: str = "infra/a") -> None:
        self.registry, self.action, self.folder = registry, action, folder
        for name, value in (("TMP_BUCKET_NAME", "tmp"), ("DONE_BUCKET_NAME", "done"), ("PACKAGE_BUCKET_NAME", "pkg")):
            monkeypatch.setenv(name, value)
        self.run = {"run_id": _RUN, "repo_name": "org/repo", "action": action, "trigger_id": "trigger-1"}
        monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _: self.run)
        self.exec_id = compose_execution_id(_RUN, folder, 0)
        prefix = f"openci-tf/org/repo/{_RUN}/{folder}/"
        self.objects = {f"{prefix}{name}": text.encode() for name, text in outputs.items()}
        self.objects |= {f"{self.exec_id}/done": b"{}", f"{self.exec_id}.zip": b"zip"}
        self.stale: set[str] = set()
        self.denied = ""
        monkeypatch.setattr(collect, "head_object", self._head)
        monkeypatch.setattr(collect, "get_object_bytes", self._read)
        monkeypatch.setattr(collect, "put_json_create_only", lambda *_: "")

    def _head(self, _bucket: str, key: str):
        if key not in self.objects:
            return None
        kind = "text/plain" if key.endswith(".out") else "application/octet-stream"
        return {
            "content_length": len(self.objects[key]), "content_type": kind,
            "last_modified": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "checksum_sha256": hashlib.sha256(self.objects[key]).hexdigest(),
        }

    def _read(self, _bucket: str, key: str, _limit: int):
        name = key.rsplit("/", 1)[-1]
        if name == self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        if name in self.stale:
            return b"Apply complete! Resources: 9 added, 9 changed, 9 destroyed."
        return self.objects.get(key)

    def collect(self, *, error: str | None = None, attempt: int = 0) -> tuple[dict, dict]:
        summary = collect.handler({
            "rules_commit": None, "rules_tree": None, "exec_id": self.exec_id, "attempt": attempt,
            "succeeded": error is None, "error": error, "steps": [], "credential_expired": False,
            "pointers": {"done": f"s3://done/{self.exec_id}/done"}, "action": self.action, "repo_name": "org/repo",
            "commit_hash": "a" * 40, "account_id": "123456789012", "folder": self.folder, "run_id": _RUN,
            "submitted_at": 1_700_000_000.0, "source_plan_run_id": "source-plan", "step_index": 1,
        }, None)
        return summary, run_registry.get_folder_record(_RUN, self.folder)


def _mutation(tool: str, action: str, name: str) -> dict[str, str]:
    return {"init.out": "ok\n", "validate.out": "ok\n", "plan-show.out": "Plan: 5 to add, 5 to change, 5 to destroy.\n",
            f"{action}.out": _text(f"{tool}-{name}")}


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_mutation_records_its_result_and_not_the_plan(monkeypatch, registry, tool, action):  # noqa: F811
    folder = _Folder(monkeypatch, registry, action, _mutation(tool, action, "apply-destroy"))
    summary, row = folder.collect()
    assert row["status"] == "succeeded"
    assert row["apply_result"]["totals"] == {"add": 0, "change": 0, "destroy": 4}
    assert "failure_details" not in row and "plan_counts" not in row
    assert "apply_result" not in summary  # the state machine has no room for it


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_failed_apply_keeps_partial_work_and_the_place_of_the_error(monkeypatch, registry, tool):  # noqa: F811
    folder = _Folder(monkeypatch, registry, "apply", _mutation(tool, "apply", "apply-fail"))
    summary, row = folder.collect(error="Error: local-exec provisioner error")
    assert summary["succeeded"] is False and not {"apply_result", "failure_details"} & summary.keys()
    assert row["status"] == "failed" and row["outcome"]["error"] == "Error: local-exec provisioner error"
    assert row["apply_result"]["completed"] == {"create": 1, "update": 1, "delete": 1}
    assert row["apply_result"]["operations"][0]["status"] == "failed"
    assert row["failure_details"] == {
        "stage": "apply", "summary": "local-exec provisioner error", "address": _BOOM, "file": "main.tf", "line": 19,
        "error_count": 1,
    }


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize(("stage", "outputs"), [
    ("init", {"init.out": "init-bad"}),
    ("validate", {"init.out": "apply-mixed", "validate.out": "validate-bad"}),
])
def test_a_failed_plan_names_its_stage_in_the_api(monkeypatch, registry, tool, stage, outputs):  # noqa: F811
    folder = _Folder(monkeypatch, registry, "plan", {key: _text(f"{tool}-{name}") for key, name in outputs.items()})
    folder.collect(error="step failed with exit code 1")
    row = _api_row(monkeypatch)
    assert (row["failure_details"]["stage"], row["failure_details"]["file"]) == (stage, "bad.tf")
    assert "detail" in row["failure_details"] and "apply_result" not in row and "plan_counts" not in row
    limited = _api_row(monkeypatch, classes=("manifest",))["failure_details"]
    place = {"stage", "file", "line", "error_count"}
    assert limited == {key: row["failure_details"][key] for key in place}


@pytest.mark.parametrize("problem", ["stale", "denied", "missing"])
def test_unreadable_evidence_never_changes_the_result(monkeypatch, registry, problem):  # noqa: F811
    folder = _Folder(monkeypatch, registry, "apply", _mutation("tofu", "apply", "apply-mixed"))
    error = None
    if problem == "stale":
        folder.stale.add("apply.out")
    elif problem == "denied":
        folder.denied = "apply.out"
    else:
        del folder.objects[next(key for key in folder.objects if key.endswith("/apply.out"))]
        error = "artifact upload failed"
    summary, row = folder.collect(error=error)
    assert summary["succeeded"] is (error is None)
    assert row["status"] == ("failed" if error else "succeeded")
    assert "apply_result" not in row and "failure_details" not in row


def test_a_new_attempt_drops_the_evidence_of_the_last(registry):  # noqa: F811
    common = dict(run_id=_RUN, folder="infra/a", account_id="123456789012")
    evidence = {"apply_result": {"completed": {"create": 1}}, "failure_details": {"stage": "apply", "summary": "x"}}
    run_registry.put_folder_attempt(**common, execution_id="e0", attempt=0, status="failed", outcome_evidence=evidence)
    assert run_registry.get_folder_record(_RUN, "infra/a")["apply_result"] == evidence["apply_result"]
    # A replay from a caller that has no evidence is still the same attempt.
    run_registry.put_folder_attempt(**common, execution_id="e0", attempt=0, status="failed")
    assert "failure_details" in run_registry.get_folder_record(_RUN, "infra/a")
    run_registry.put_folder_attempt(**common, execution_id="e1", attempt=1, status="succeeded")
    assert not evidence.keys() & run_registry.get_folder_record(_RUN, "infra/a").keys()


def test_why_resolution_stopped_is_kept_on_the_run(monkeypatch):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    saved = []
    monkeypatch.setattr(resolve, "set_run_failure", lambda run_id, **fields: saved.append((run_id, fields)))
    error = ConfigResolutionError("unknown folder: infra/missing, token=aabb")
    monkeypatch.setattr(resolve, "_resolve", lambda *_: (_ for _ in ()).throw(error))
    with pytest.raises(ConfigResolutionError) as raised:
        resolve.handler({"run_id": _RUN}, None)
    assert raised.value is error
    assert saved == [(_RUN, {"stage": "resolve", "summary": "unknown folder: infra/missing, token=***"})]

    def denied(*_, **__):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "UpdateItem")

    monkeypatch.setattr(resolve, "set_run_failure", denied)
    with pytest.raises(ConfigResolutionError):
        resolve.handler({"run_id": _RUN}, None)


_KEY = "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n\nsample-secret\n-----END RSA PRIVATE KEY-----"
_SECRETS = [
    "token: Bearer sample-secret", "Authorization: Basic c2FtcGxlLXNlY3JldA==", "token=Basic sample-secret",
    "PRIVATE_KEY=" + _KEY, "token: " + _KEY, "https://user:sample-secret@host/x", "password = 'sample-secret'",
]


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError("sample-secret for url: https://host/sample-secret", response=response)


def _json_error():
    return requests.JSONDecodeError("sample-secret", "sample-secret", 0)


def _yaml_error():
    with pytest.raises(yaml.YAMLError) as raised:
        yaml.safe_load("account_alias: dev\ntoken: 'sample-secret\nsize: [")
    return raised.value


def _stop_resolution(monkeypatch, error):
    """Fail the first outside call of the real handler. Return what the run keeps."""
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    saved = []
    monkeypatch.setattr(resolve, "set_run_failure", lambda _run, **fields: saved.append(fields))
    monkeypatch.setattr(resolve, "get_github_token", lambda _path: (_ for _ in ()).throw(error))
    event = {
        "run_id": _RUN, "action": "plan", "settings": {"ssm_openci_tf_github_token": "/x"},
        "webhook_info": {"repo_name": "acme/iac"},
    }
    with pytest.raises(type(error)) as raised:
        resolve.handler(event, None)
    assert raised.value is error
    [failure] = saved
    assert failure["stage"] == "resolve"
    return failure["summary"]


@pytest.mark.parametrize(("error", "summary"), [
    (UnicodeDecodeError("utf-8", b"sample-secret", 0, 1, "sample-secret"),
     "a value in the request or the configuration could not be read"),
    (json.JSONDecodeError("sample-secret", "sample-secret", 0),
     "a value in the request or the configuration could not be read"),
    (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "arn sample-secret"}}, "GetParameter"),
     "AWS refused GetParameter (AccessDeniedException)"),
    (EndpointConnectionError(endpoint_url="https://sample-secret"),
     "AWS could not be reached or its credentials are not usable"),
    (_http_error(404), "GitHub answered a request with HTTP 404"),
    (requests.ConnectionError("sample-secret"), "GitHub gave no usable answer"),
    (_json_error(), "GitHub gave no usable answer"),
    (subprocess.TimeoutExpired(["git", "sample-secret"], 60), "git did not finish in time"),
    (_yaml_error(), None),
], ids=lambda value: type(value).__name__)
def test_a_message_that_is_not_ours_never_reaches_the_run(monkeypatch, error, summary):
    kept = _stop_resolution(monkeypatch, error)
    assert "sample-secret" not in kept
    if summary is None:
        assert re.fullmatch(r"a configuration file is not valid YAML at line \d", kept)
    else:
        assert kept == summary


@pytest.mark.parametrize("secret", _SECRETS)
@pytest.mark.parametrize("padding", [0, 200, 245])
def test_no_secret_shape_survives_in_a_reason_or_an_error(monkeypatch, secret, padding):
    message = "x" * padding + " " + secret
    kept = _stop_resolution(monkeypatch, ConfigResolutionError(message))
    printed = parse_failure_details(f"\nError: refused {message}\n\n  on main.tf line 3:\n\nsent {message}\n")
    for text in (kept, json.dumps(printed)):
        assert "sample-secret" not in text and "c2FtcGxl" not in text
    assert len(kept) <= 256


def test_a_failed_folder_without_a_printed_error_has_no_details():
    assert parse_failure_details("Terraform crashed\n") is None
