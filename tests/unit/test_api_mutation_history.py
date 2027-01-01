# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who can read recorded apply and destroy runs, and what those answers hold."""
from __future__ import annotations

import json
from typing import Any

import pytest

from src.domain.run.folder_id import encode_folder_id
from src.platform.aws.run_registry import _shared
from src.platform.aws.run_registry.keys import repo_gsi_pk, repo_gsi_sk, run_meta_sk, run_pk
from src.services.api import handler as api

_CALLER = "arn:aws:iam::123456789012:role/console"
_MACHINES = "arn:aws:states:us-east-1:123456789012:stateMachine:"
_EXECUTIONS = "arn:aws:states:us-east-1:123456789012:execution:"
_TOTALS = {"add": 1, "change": 0, "destroy": 2}
_MUTATIONS = ["apply", "destroy"]


class _Registry:
    """The run table, with one page per query."""

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.folders: dict[str, list[dict[str, Any]]] = {}

    def add(self, run_id: str, action: str, *folders: dict[str, Any], trigger_id: str = "trigger-1", **fields: Any) -> None:
        created = 100 + len(self.runs)
        self.runs[run_id] = {
            "pk": run_pk(run_id), "sk": run_meta_sk(),
            "gsi1pk": repo_gsi_pk(trigger_id), "gsi1sk": repo_gsi_sk(created, run_id),
            "gsi2pk": "private-index", "run_id": run_id, "trigger_id": trigger_id, "repo_name": "org/repo",
            "commit_hash": "a" * 40, "action": action, "status": "succeeded",
            "ingress_source": "github", "idempotency_key": "private-delivery", "request_fingerprint": "private-print",
            "command_comment_id": 424242, "notification_target": {"type": "github_pr", "pr_number": 7, "extra": "private-extra"},
            "created_at": created, "updated_at": created, "expire_ttl": 9_999_999_999, "new_stored_field": "private-new",
            **fields,
        }
        self.folders[run_id] = [
            {
                "pk": run_pk(run_id), "sk": f"folder#{index}", "run_id": run_id, "folder": "infra/a",
                "account_id": "123456789012", "execution_id": f"{run_id}.x.0", "attempt": 0, "status": "succeeded",
                "step_index": 1, "updated_at": created, "expire_ttl": 9_999_999_999, "status_rank": 2,
                "manifest_s3_uri": "s3://private-bucket/manifest.json", "manifest_sha256": "b" * 64,
                "state_location": "s3://private-bucket/state", **folder,
            }
            for index, folder in enumerate(folders)
        ]

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        run = self.runs.get(Key["pk"].removeprefix("run#"))
        if Key["sk"] == run_meta_sk():
            return {"Item": run} if run else {}
        rows = self.folders.get(Key["pk"].removeprefix("run#"), [])
        return {"Item": rows[0]} if rows else {}

    def query(self, *, ExpressionAttributeValues: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        key = ExpressionAttributeValues[":pk"]
        if "IndexName" not in kwargs:
            return {"Items": self.folders.get(key.removeprefix("run#"), [])}
        return {"Items": sorted(
            (run for run in self.runs.values() if run["gsi1pk"] == key), key=lambda run: run["gsi1sk"], reverse=True,
        )}


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> _Registry:
    table = _Registry()
    monkeypatch.setattr(_shared, "_table", lambda: table)
    monkeypatch.setenv("TMP_BUCKET_NAME", "private-bucket")
    monkeypatch.setenv("DONE_BUCKET_NAME", "private-done")
    monkeypatch.setenv("STEP_FUNCTION_ARN", _MACHINES + "openci-tf")
    monkeypatch.setenv("APPLY_STEP_FUNCTION_ARN", _MACHINES + "openci-tf-apply")
    monkeypatch.setenv("DESTROY_STEP_FUNCTION_ARN", _MACHINES + "openci-tf-destroy")

    def no_storage(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the history must not read storage")

    for name in ("get_bounded_json", "get_object_bytes", "head_object", "presign_get", "read_bounded"):
        monkeypatch.setattr(api, name, no_storage)
    return table


@pytest.fixture
def call(monkeypatch: pytest.MonkeyPatch):
    def send(
        route: str, run_id: str = "run-1", *, granted: bool = True, text: bool = True,
        query: dict[str, str] | None = None, policy: dict[str, Any] | None = None, body: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        monkeypatch.setenv("API_CALLER_POLICY_JSON", json.dumps({_CALLER: {
            "trigger_ids": ["trigger-1"], "actions": ["plan", "drift", "report"],
            "artifact_classes": ["manifest", "json", *(["text"] if text else [])], "binary_plan": True,
            "read_classes": ["admin", *(["mutation_history"] if granted else [])], **(policy or {}),
        }}))
        answer = api.handler({
            "requestContext": {"routeKey": route, "authorizer": {"iam": {"userArn": _CALLER}}},
            "pathParameters": {"run_id": run_id, "folder": encode_folder_id("infra/a")},
            "queryStringParameters": query, "body": body,
        }, None)
        return answer["statusCode"], json.loads(answer["body"])

    return send


_RUN, _FOLDERS, _LIST = "GET /runs/{run_id}", "GET /runs/{run_id}/folders", "GET /runs"


@pytest.mark.parametrize("action", _MUTATIONS)
def test_history_needs_its_own_read_class(registry: _Registry, call, action: str) -> None:
    registry.add("run-0", "plan")
    registry.add("run-1", action, {"apply_result": {"totals": _TOTALS}})
    for route in (_RUN, _FOLDERS):
        assert call(route, granted=False) == (403, {"error": "caller is not authorized for this action"})
        assert call(route)[0] == 200
    status, listed = call(_LIST, granted=False)
    assert (status, [run["run_id"] for run in listed["runs"]], set(listed)) == (200, ["run-0"], {"runs"})
    status, listed = call(_LIST)
    assert (status, [run["run_id"] for run in listed["runs"]]) == (200, ["run-1", "run-0"])
    assert listed["mutation_history"] is True


def test_history_stays_inside_the_repositories_of_the_caller(registry: _Registry, call) -> None:
    registry.add("run-1", "apply", {}, trigger_id="trigger-2")
    for route in (_RUN, _FOLDERS):
        assert call(route) == (403, {"error": "caller is not authorized for this repository"})
    assert call(_LIST)[1]["runs"] == []
    assert call(_LIST, query={"trigger_id": "trigger-2"})[0] == 403


def test_destroy_previews_stay_closed(registry: _Registry, call) -> None:
    registry.add("run-1", "plan_destroy", {"plan_counts": _TOTALS})
    assert [call(route)[0] for route in (_RUN, _FOLDERS)] == [403, 403]
    assert call(_LIST)[1]["runs"] == []


@pytest.mark.parametrize("action", _MUTATIONS)
def test_history_opens_no_manifest_artifact_or_plan(registry: _Registry, call, action: str) -> None:
    registry.add("run-1", action, {})
    path = "GET /runs/{run_id}/folders/{folder}"
    assert call(f"{path}/manifest")[0] == 403
    for query in ({"view": "plan"}, {"name": "init.out"}, {"name": "plan.tfplan"}, {"name": "plan-metadata.json"}):
        assert call(f"{path}/artifacts", query=query) == (403, {"error": "caller is not authorized for this action"})


@pytest.mark.parametrize("action", _MUTATIONS)
def test_history_cannot_start_a_change(call, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    def refuse(*_args: Any) -> None:
        raise AssertionError("no run may start")

    monkeypatch.setattr(api, "start_run_from_request", refuse)
    request = {
        "trigger_id": "trigger-1", "commit_hash": "a" * 40, "action": action, "folder_mode": "explicit",
        "folders": ["infra/a"], "idempotency_key": "key-12345678", "notification_target": {"type": "registry"},
    }
    assert call("POST /runs", body=json.dumps(request))[0] == 400
    # The policy itself still cannot name these actions.
    assert call(_LIST, policy={"actions": [action]}) == (
        403, {"error": f"unsupported API caller policy actions: {action}"},
    )


@pytest.mark.parametrize("text", [True, False])
def test_answers_hold_only_named_fields(registry: _Registry, call, text: bool) -> None:
    registry.add(
        "run-1", "apply",
        {
            "outcome": {"succeeded": False, "error": "step failed with exit code 1", "reply": "private-reply"},
            "plan_counts": _TOTALS, "resource_changes": [{"address": "aws_a.private", "action": "delete"}],
            "apply_result": {"totals": _TOTALS, "operations": [], "raw": "private-raw"},
            "deadline_at": "private-deadline",
        },
        sfn_execution_arn=_EXECUTIONS + "openci-tf-apply:run-1", requested_by="sample-a", confirmed_by="sample-b",
    )
    answers = [call(route, text=text)[1] for route in (_RUN, _FOLDERS, _LIST)]
    assert "private" not in json.dumps(answers)
    assert not any(name in json.dumps(answers) for name in ("s3://", "arn:aws", "424242", "idempotency"))
    run, folders, listed = answers
    assert listed["runs"] == [run]
    assert run == {
        "run_id": "run-1", "trigger_id": "trigger-1", "repo_name": "org/repo", "commit_hash": "a" * 40,
        "action": "apply", "status": "succeeded", "created_at": 100, "updated_at": 100, "expire_ttl": 9_999_999_999,
        "requested_by": "sample-a", "confirmed_by": "sample-b", "phase": "confirmation",
        "notification_target": {"type": "github_pr", "pr_number": 7},
    }
    assert folders["folders"][0]["outcome"] == {"error": "step failed with exit code 1"}
    assert folders["folders"][0]["folder_id"] == encode_folder_id("infra/a")


@pytest.mark.parametrize(
    ("action", "fields", "phase"),
    [
        ("apply", {"sfn_execution_arn": _EXECUTIONS + "openci-tf:run-1"}, "request"),
        ("destroy", {"sfn_execution_arn": _EXECUTIONS + "openci-tf:run-1"}, "request"),
        ("apply", {"sfn_execution_arn": _EXECUTIONS + "openci-tf-apply:run-1"}, "confirmation"),
        ("destroy", {"sfn_execution_arn": _EXECUTIONS + "openci-tf-destroy:run-1"}, "confirmation"),
        ("apply", {"confirmed_by": "sample-b"}, "confirmation"),
        ("apply", {"requested_by": "sample-a"}, None),
        ("apply", {"sfn_execution_arn": _EXECUTIONS + "openci-tf-other:run-1"}, None),
        ("destroy", {"sfn_execution_arn": _EXECUTIONS + "openci-tf-apply:run-1"}, None),
    ],
)
def test_a_request_is_not_a_confirmed_run(registry: _Registry, call, action: str, fields: dict[str, Any], phase) -> None:
    registry.add("run-1", action, **fields)
    assert call(_RUN)[1].get("phase") == phase


def test_a_missing_result_is_never_zero(registry: _Registry, call) -> None:
    registry.add(
        "run-1", "apply", {"status": "failed"},
        {"apply_result": {"totals": {"add": 0, "change": 0, "destroy": 0}, "operations": []}},
        {"apply_result": {"totals": {"add": 1}, "completed": {"create": 1, "update": 0, "delete": 0}, "operations": []}},
    )
    missing, zero, partial = call(_FOLDERS)[1]["folders"]
    assert "apply_result" not in missing
    assert zero["apply_result"] == {"totals": {"add": 0, "change": 0, "destroy": 0}, "operations": []}
    assert partial["apply_result"] == {"completed": {"create": 1, "update": 0, "delete": 0}, "operations": []}


def test_addresses_and_error_text_need_the_text_class(registry: _Registry, call) -> None:
    registry.add("run-1", "destroy", {
        "status": "failed",
        "outcome": {"error": "deleting aws_a.one: limit exceeded"},
        "failure_details": {
            "stage": "destroy", "summary": "limit for aws_a.one", "file": "main.tf", "line": 9, "error_count": 2,
            "errors": [{"summary": "limit for aws_a.two"}],
        },
        "apply_result": {
            "completed": {"create": 0, "update": 0, "delete": 1}, "operations_truncated": True,
            "operations": [{"address": "aws_a.one", "action": "delete", "status": "failed"}],
        },
    })
    row = call(_FOLDERS, text=False)[1]["folders"][0]
    assert "aws_a" not in json.dumps(row)
    assert row["apply_result"] == {"completed": {"create": 0, "update": 0, "delete": 1}}
    assert row["failure_details"] == {"stage": "destroy", "file": "main.tf", "line": 9, "error_count": 2}
    full = call(_FOLDERS)[1]["folders"][0]
    assert full["apply_result"]["operations"] == [{"address": "aws_a.one", "action": "delete", "status": "failed"}]
    assert full["apply_result"]["operations_truncated"] is True


def test_stored_secrets_are_hidden_again(registry: _Registry, call) -> None:
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    registry.add("run-1", "apply", {
        "status": "failed", "outcome": {"error": f"denied for {key}"},
        "failure_details": {"stage": "apply", "error_count": 1, "errors": [{"summary": f"denied for {key}"}]},
        "apply_result": {"operations": [{"address": f'aws_a.one["{key}"]', "action": "create", "status": "failed"}]},
    })
    row = call(_FOLDERS)[1]["folders"][0]
    assert key not in json.dumps(row)
    assert row["apply_result"]["operations"][0]["address"] == 'aws_a.one["***"]'


@pytest.mark.parametrize("action", _MUTATIONS)
@pytest.mark.parametrize("text", [True, False], ids=["full", "limited"])
def test_every_reader_gets_the_stage_that_proves_no_folder_started(
    registry: _Registry, call: Any, action: str, text: bool
) -> None:
    """The console says that such a run changed nothing. The stage is its only proof, next to the absent folders."""
    failure = {"stage": "resolve", "summary": "another run holds folder 'infra/a', so nothing was started"}
    registry.add("run-1", action, status="failed", failure=failure, confirmed_by="bob")

    status, run = call(_RUN, text=text)
    assert (status, run["failure"]) == (200, failure)
    assert call(_FOLDERS, text=text)[1]["folders"] == []
