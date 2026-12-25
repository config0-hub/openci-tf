# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The input that the read state machine hands to its final render."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import boto3
import pytest

from src.services.render import handler as render_handler
from src.services.resolve import validate_and_resolve
from tests.helpers.asl_reachability import render_read_outer_definition

_COMMIT = "a" * 40
_ACCOUNT = "123456789012"
_RUN_ID = "1800000000500.782994e3"
_EXECUTION_ARN = f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf:{_RUN_ID}"
_CHILD_OUTPUT = {
    "exec_id": "child-exec-1",
    "succeeded": True,
    "pointers": {"plan_metadata": "s3://tmp-bucket/plan-metadata.json"},
    "attempt": 0,
    "manifest_s3_uri": "s3://tmp-bucket/manifest.json",
    "manifest_sha256": "b" * 64,
}
_WEBHOOK_INFO = {
    "event_type": "issue_comment",
    "action": "plan",
    "repo_name": "org/repo",
    "commit_hash": _COMMIT,
    "trigger_id": "trigger-1",
    "ingress_source": "github",
    "idempotency_key": "delivery-1",
    "notification_target": {"type": "github_pr", "pr_number": 7},
    "pr_number": 7,
    "comment_id": 4242,
    "username": "octocat",
    "comment_body": "tf plan infra/a",
}
_SETTINGS = {
    "git_url": "https://github.com/org/repo.git",
    "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
    "ssm_infracost_api_key": "",
    "upstream_urls": {
        "tofu": "https://downloads.example/tofu",
        "tfsec": "https://downloads.example/tfsec",
        "infracost": "https://downloads.example/infracost",
    },
}


class _Aws:
    """The row of one account alias, the clone token and free folder locks."""

    name = "locks"

    def resource(self, _service: str, **_kwargs: Any) -> "_Aws":
        return self

    def Table(self, _name: str) -> "_Aws":
        return self

    def client(self, _service: str, **_kwargs: Any) -> "_Aws":
        return self

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        assert Key == {"pk": "account", "sk": "target"}
        return {
            "Item": {
                "account_id": _ACCOUNT,
                "role_name": "openci-tf-executor-readonly",
                "external_id": "openci-tf-0123456789abcdef",
                "max_ttl": 3600,
            }
        }

    def get_parameter(self, **_kwargs: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "clone-token"}}

    def transact_write_items(self, **_kwargs: Any) -> None:
        return None


def _read(path: str, state: Any, context: dict[str, Any]) -> Any:
    """Read one JSONPath such as ``$``, ``$.a.b``, ``$[1].a`` or ``$$.Execution.Id``."""
    value: Any = context if path.startswith("$$") else state
    for part in re.findall(r"[^.\[\]]+", path.lstrip("$")):
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _fill(template: Any, state: Any, context: dict[str, Any]) -> Any:
    if not isinstance(template, dict):
        return template
    return {
        key.removesuffix(".$"): _read(value, state, context)
        if key.endswith(".$")
        else _fill(value, state, context)
        for key, value in template.items()
    }


def _is_true(rule: dict[str, Any], state: dict[str, Any]) -> bool:
    if "And" in rule:
        return all(_is_true(part, state) for part in rule["And"])
    if "IsPresent" in rule:
        try:
            _read(rule["Variable"], state, {})
        except KeyError:
            return not rule["IsPresent"]
        return rule["IsPresent"]
    value = _read(rule["Variable"], state, {})
    if "BooleanEquals" in rule:
        return value is rule["BooleanEquals"]
    if "NumericLessThanPath" in rule:
        return value < _read(rule["NumericLessThanPath"], state, {})
    raise NotImplementedError(f"choice rule {rule}")


class _ReadRun:
    """Walk the rendered state machine and stop at the input of RenderPR.

    Resolve and the folder normalizer are the real handlers. The placeholder and
    the child run answer without doing anything.
    """

    def __init__(self) -> None:
        self.render_pr_input: dict[str, Any] | None = None

    def walk(self, states: dict[str, Any], name: str, value: Any, item: Any = None) -> Any:
        context = {"Execution": {"Id": _EXECUTION_ARN}, "Map": {"Item": {"Value": item}}}
        while True:
            state = states[name]
            if state["Type"] == "Choice":
                name = next(
                    (rule["Next"] for rule in state["Choices"] if _is_true(rule, value)),
                    state["Default"],
                )
                continue
            payload = _fill(state["Parameters"], value, context) if "Parameters" in state else value
            if name == "RenderPR":
                self.render_pr_input = payload
                return value
            # Step Functions carries JSON, so a tuple or an int key would not survive.
            result = json.loads(json.dumps(self._result(name, state, value, payload, context)))
            if "ResultSelector" in state:
                result = _fill(state["ResultSelector"], result, context)
            result_path = state.get("ResultPath", "$")
            if result_path == "$":
                value = result
            elif result_path is not None:
                value = {**value, result_path.removeprefix("$."): result}
            if state.get("End"):
                return value
            name = state["Next"]

    def _result(
        self, name: str, state: dict[str, Any], value: Any, payload: Any, context: dict[str, Any]
    ) -> Any:
        if state["Type"] == "Map":
            iterator = state["Iterator"]
            return [
                self.walk(
                    iterator["States"],
                    iterator["StartAt"],
                    _fill(
                        state["ItemSelector"],
                        value,
                        {**context, "Map": {"Item": {"Value": item}}},
                    ),
                    item,
                )
                for item in _read(state["ItemsPath"], value, context)
            ]
        if state["Type"] == "Parallel":
            return [
                self.walk(branch["States"], branch["StartAt"], payload)
                for branch in state["Branches"]
            ]
        if state["Type"] == "Pass":
            return state.get("Result", payload)
        assert state["Type"] == "Task", (name, state["Type"])
        if state["Resource"].startswith("arn:aws:states:::states:startExecution.sync"):
            return {"Status": "SUCCEEDED", "Output": _CHILD_OUTPUT}
        if name == "ValidateAndResolve":
            return validate_and_resolve.handler(payload, None)
        if payload.get("placeholder") is True:
            return {"placeholder_rendered": True}
        assert payload["normalize_folder_outcome"] is True, name
        return render_handler.handler(payload, None)


def test_render_pr_input_for_a_one_folder_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = tmp_path / "infra/a/.openci_tf/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("account_alias: target\ntimeout: 600\n", encoding="utf-8")
    aws = _Aws()
    monkeypatch.setattr(boto3, "client", aws.client)
    monkeypatch.setattr(boto3, "resource", aws.resource)
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.5)
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.setattr(
        validate_and_resolve, "shallow_clone", lambda *_a, **_k: str(tmp_path)
    )
    monkeypatch.setattr(validate_and_resolve, "cleanup_clone", lambda *_a: None)
    monkeypatch.setattr(
        validate_and_resolve, "resolve_rules", lambda *_a, **_k: (None, None)
    )
    run = _ReadRun()

    run.walk(
        render_read_outer_definition()["States"],
        "ValidateAndResolve",
        {
            "run_id": _RUN_ID,
            "webhook_info": _WEBHOOK_INFO,
            "settings": _SETTINGS,
            "action": "plan",
            "folders": ["infra/a"],
            "all_flag": False,
            "affected_flag": False,
            "ingress_source": "github",
            "notification_target": {"type": "github_pr", "pr_number": 7},
        },
    )

    assert run.render_pr_input == {
        "webhook_info": _WEBHOOK_INFO,
        "settings": _SETTINGS,
        "action": "plan",
        "run_id": _RUN_ID,
        # 600 s for the folder and 140 s for the engine around it.
        "deadline_at": "2027-01-15T08:12:20Z",
        "notification_target": {"type": "github_pr", "pr_number": 7},
        "steps": [],
        "step_count": 0,
        "outcomes": [
            {
                "folder": "infra/a",
                "account_id": _ACCOUNT,
                "execution_id": "child-exec-1",
                "output": _CHILD_OUTPUT,
                "step_index": 0,
            }
        ],
        "skipped": [],
        "no_op_reason": None,
        "folders": ["infra/a"],
        "all_flag": False,
        "affected_flag": False,
        "pipeline_plan_focus": False,
        "pipeline_mutation_plan_first": False,
        "pending_mutation_action": None,
        "execution_arn": _EXECUTION_ARN,
    }
