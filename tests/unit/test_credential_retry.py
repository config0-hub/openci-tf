# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Typed credential-expiry bookkeeping and one-retry equivalence tests."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from src.services.run_folder import persist_retry_attempt, poll_done, write_failure_manifest
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


def _state(*, action: str = "plan", attempt: int = 0) -> dict:
    state = {
        "rules_commit": None, "rules_tree": None,
        "run_id": "r" * 32,
        "folder": "infra/a",
        "action": action,
        "account_id": "123456789012",
        "attempt": attempt,
        "budget": 60,
        "folder_config": {"account_alias": "target"},
        "upstream_urls": {"tofu:1.10.6": "https://example.invalid/tofu"},
        "repo_name": "org/repo",
        "git_url": "https://github.com/org/repo.git",
        "commit_hash": "a" * 40,
        "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
        "ssm_infracost_api_key": "",
        "error": {"Error": "CredentialExpiredError", "Cause": "expired"},
    }
    if action in {"apply", "destroy"}:
        state["source_plan_run_id"] = "plan-run"
        state["folder_pin"] = {"source_run_id": "plan-run", "plan_sha256": "b" * 64}
    return state


def test_bookkeeping_persists_evidence_before_returning_resubmit(monkeypatch):
    calls: list[str] = []
    captured_manifest: dict = {}
    build_failure = write_failure_manifest.build_failure

    def build(
        event: dict, execution_started_at: object
    ) -> write_failure_manifest.FailureRecord:
        calls.append("manifest")
        captured_manifest.update(event)
        return build_failure(event, execution_started_at)

    def persist(**_kwargs: object) -> None:
        calls.append("registry")

    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(write_failure_manifest, "build_failure", build)
    monkeypatch.setattr(persist_retry_attempt, "put_folder_attempt", persist)

    resubmit = persist_retry_attempt.handler(
        {
            "event": _state(),
            "execution_started_at": "2026-01-01T00:00:00Z",
        },
        object(),
    )

    assert calls == ["manifest", "registry"]
    assert captured_manifest["credential_expired"] is True
    assert resubmit["attempt"] == 1
    assert resubmit["submitted_at"] == "2026-01-01T00:00:00Z"
    assert "error" not in resubmit


def _json_path(state: dict[str, Any], path: str) -> object:
    value: object = state
    for part in path.removeprefix("$.").split("."):
        if not isinstance(value, dict) or part not in value:
            raise KeyError(path)
        value = value[part]
    return value


def _matches_choice_rule(rule: dict[str, Any], state: dict[str, Any]) -> bool:
    if "And" in rule:
        return all(_matches_choice_rule(item, state) for item in rule["And"])
    path = rule["Variable"]
    if "IsPresent" in rule:
        try:
            _json_path(state, path)
        except KeyError:
            return rule["IsPresent"] is False
        return rule["IsPresent"] is True
    value = _json_path(state, path)
    if "StringEquals" in rule:
        return value == rule["StringEquals"]
    if "BooleanEquals" in rule:
        return value is rule["BooleanEquals"]
    if "NumericLessThan" in rule:
        return isinstance(value, (int, float)) and value < rule["NumericLessThan"]
    raise ValueError(f"unsupported Choice rule: {rule}")


def test_second_credential_expiry_without_probe_routes_to_failure_manifest() -> None:
    route = load_rendered_run_folder_definition("read")["States"][
        "RouteProbeOutcome"
    ]
    state = {
        **_state(attempt=1),
        "error": {
            "Error": "CredentialExpiredError",
            "Cause": "target session expired again",
        },
    }
    assert "probe" not in state

    selected = route["Default"]
    for rule in route["Choices"]:
        if _matches_choice_rule(rule, state):
            selected = rule["Next"]
            break

    assert selected == "WriteFailureManifest"


def test_terminal_named_expiry_remains_classified_after_retry() -> None:
    event = {
        **_state(attempt=1),
        "error": {
            "Error": "CredentialExpiredError",
            "Cause": "target session expired",
        },
    }

    assert persist_retry_attempt.write_failure_manifest._credential_expired(event) is True


def test_bookkeeping_refuses_a_second_retry() -> None:
    with pytest.raises(ValueError, match="only permits attempt 0"):
        persist_retry_attempt.CredentialRetry.from_event(
            {
                "event": _state(attempt=1),
                "execution_started_at": "2026-01-01T00:00:00Z",
            }
        )


def test_raw_failure_state_is_unwrapped_without_leaking_map_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifests: list[dict[str, Any]] = []
    registry_writes: list[dict[str, Any]] = []
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("LANE_MODE", "read")
    monkeypatch.setattr(
        write_failure_manifest,
        "put_json_create_only",
        lambda _bucket, _key, manifest: manifests.append(manifest),
    )
    monkeypatch.setattr(
        write_failure_manifest,
        "put_folder_attempt",
        lambda **kwargs: registry_writes.append(kwargs),
    )
    raw_state = {
        **_state(),
        "error": {"Error": "PrepareError", "Cause": "prepare failed"},
        "folder_config": {"private": "FOLDER_CONFIG_LEAK_SENTINEL"},
        "upstream_urls": {
            "tofu": "https://UPSTREAM_URLS_LEAK_SENTINEL.invalid/archive"
        },
        "ssm_openci_tf_github_token": "SSM_GITHUB_LEAK_SENTINEL",
        "ssm_infracost_api_key": "SSM_INFRACOST_LEAK_SENTINEL",
    }

    summary = write_failure_manifest.handler(
        {
            "event": raw_state,
            "execution_started_at": "2026-01-01T00:00:00Z",
        },
        object(),
    )

    assert len(manifests) == 1
    assert len(registry_writes) == 1
    encoded_outputs = [
        json.dumps(manifests[0], sort_keys=True),
        json.dumps(summary, sort_keys=True),
        json.dumps(registry_writes[0]["outcome"], sort_keys=True),
    ]
    for encoded in encoded_outputs:
        for sentinel in (
            "folder_config",
            "upstream_urls",
            "ssm_openci_tf_github_token",
            "ssm_infracost_api_key",
            "FOLDER_CONFIG_LEAK_SENTINEL",
            "UPSTREAM_URLS_LEAK_SENTINEL",
            "SSM_GITHUB_LEAK_SENTINEL",
            "SSM_INFRACOST_LEAK_SENTINEL",
        ):
            assert sentinel not in encoded
    assert manifests[0]["generated_at"] == "2026-01-01T00:00:00Z"
    assert summary["error"] == "prepare failed"


def test_unsafe_action_reason_is_synthesized_after_reject_state_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANE_MODE", "read")
    reason = write_failure_manifest._failure_reason({"action": "apply"})
    assert "action apply not allowed in read lane" in reason


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_mutation_bookkeeping_preserves_plan_pin(action: str) -> None:
    retry = persist_retry_attempt.CredentialRetry.from_event(
        {
            "event": _state(action=action),
            "execution_started_at": "2026-01-01T00:00:00Z",
        }
    )
    resubmit = retry.resubmit_state()
    assert resubmit["source_plan_run_id"] == "plan-run"
    assert resubmit["folder_pin"]["plan_sha256"] == "b" * 64


def _route_selected(state: dict[str, Any], lane: str = "read") -> str:
    route = load_rendered_run_folder_definition(lane)["States"]["RouteProbeOutcome"]
    for rule in route["Choices"]:
        if _matches_choice_rule(rule, state):
            return rule["Next"]
    return route["Default"]


def test_caught_expiry_cannot_restart_a_pending_probe() -> None:
    """A freshly caught CredentialExpiredError must outrank a stale pending probe."""
    state = {
        **_state(attempt=0),
        "attempt": 0,
        "probe": {"probe_status": "pending", "exec_id": "e" * 32, "attempt": 0},
        "error": {"Error": "CredentialExpiredError", "Cause": "expired mid poll"},
    }
    assert _route_selected(state) == "WriteFailureManifest"


def test_stale_error_cannot_resubmit_a_completed_probe() -> None:
    state = {
        **_state(attempt=0),
        "attempt": 0,
        "probe": {
            "probe_status": "complete",
            "succeeded": True,
            "exec_id": "e" * 32,
            "attempt": 0,
        },
        "error": {"Error": "CredentialExpiredError", "Cause": "stale"},
    }
    assert _route_selected(state) == "WriteFailureManifest"


def test_exhausted_mid_loop_expiry_terminates_instead_of_polling_forever() -> None:
    """At attempt 1 a caught expiry must go to the failure manifest even when a
    stale pending probe is still in state (old graphs' terminal semantics)."""
    state = {
        **_state(attempt=1),
        "attempt": 1,
        "probe": {"probe_status": "pending", "exec_id": "e" * 32, "attempt": 1},
        "error": {"Error": "CredentialExpiredError", "Cause": "expired again"},
    }
    assert _route_selected(state) == "WriteFailureManifest"


def test_error_free_probe_statuses_route_unchanged() -> None:
    for status, expected in (
        ("pending", "WaitBeforeProbe"),
        ("complete", "Collect"),
        ("terminal", "Collect"),
        ("expired", "WriteFailureManifest"),
    ):
        state = {**_state(attempt=0), "probe": {"probe_status": status}}
        state.pop("error")
        assert _route_selected(state) == expected, status


def _accepted(action: str) -> dict:
    state = _state(action=action)
    del state["error"]
    state["deadline_at"] = "2099-01-01T00:00:00Z"
    state["result"] = {
        "exec_id": "run.infra.0", "attempt": 0, "submitted_at": 100,
        "submission_status": "accepted", "done_baseline_version_id": "old",
    }
    return state


def _marker(*, failed=False, version="new"):
    status = "failed" if failed else "succeeded"
    step = {"step_name": "step-0", "status": status, "duration_seconds": 1,
            "exit_code": 1 if failed else 0, "output": "ExpiredToken"}
    return (
        {"trigger_id": "run.infra.0", "status": status, "steps": [step]},
        {"last_modified": datetime.fromtimestamp(101, timezone.utc), "version_id": version},
    )


@pytest.mark.parametrize("lane", ["read", "apply", "destroy"])
@pytest.mark.parametrize("previous_poll", [False, True])
def test_expired_observer_reconciles_original_marker(monkeypatch, lane, previous_poll):
    state = _accepted("plan" if lane == "read" else lane)
    if previous_poll:
        state["probe"] = {"probe_status": "pending", "attempt": 0, "exec_id": "run.infra.0"}
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    read = Mock(side_effect=[
        ClientError({"Error": {"Code": "ExpiredToken"}}, "GetObject"),
        ReadTimeoutError(endpoint_url="https://example.invalid"),
        _marker(version="old"), _marker(),
    ])
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", read)
    for _ in range(3):
        state["probe"] = poll_done.handler(state, None)
        assert _route_selected(state, lane) == "WaitForWake"
    state["probe"] = poll_done.handler(state, None)
    assert _route_selected(state, lane) == ("Collect" if lane == "read" else "CollectMutation")
    assert state["probe"]["succeeded"]
    assert [c.args[1] for c in read.call_args_list] == ["run.infra.0/done"] * 4
    state["deadline_at"] = "2000-01-01T00:00:00Z"
    state["probe"] = poll_done.handler(state, None)
    assert _route_selected(state, lane) == "WriteFailureManifest"
    assert read.call_count == 4


@pytest.mark.parametrize("lane", ["read", "apply", "destroy"])
def test_terminal_step_expiry_can_only_repeat_a_read(monkeypatch, lane):
    state = _accepted("plan" if lane == "read" else lane)
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", Mock(return_value=_marker(failed=True)))
    state["probe"] = poll_done.handler(state, None)
    assert state["probe"]["credential_expired"] and not state["probe"]["succeeded"]
    if lane == "read":
        assert _route_selected(state, lane) == "BookkeepCredentialRetry"
        state["probe"]["attempt"] = 1
        assert _route_selected(state, lane) == "Collect"
    else:
        assert _route_selected(state, lane) == "CollectMutation"


@pytest.mark.parametrize("lane", ["apply", "destroy"])
def test_caught_expiry_after_acceptance_never_resubmits(lane):
    state = _accepted(lane)
    state["error"] = {"Error": "CredentialExpiredError"}
    assert _route_selected(state, lane) != "BookkeepCredentialRetry"
    with pytest.raises(ValueError, match="submitted mutation"):
        persist_retry_attempt.CredentialRetry.from_event(state)


@pytest.mark.parametrize("lane", ["read", "apply", "destroy"])
def test_only_first_preparation_expiry_retries(lane):
    action = "plan" if lane == "read" else lane
    assert _route_selected(_state(action=action), lane) == "BookkeepCredentialRetry"
    assert _route_selected(_state(action=action, attempt=1), lane) == "WriteFailureManifest"


@pytest.mark.parametrize("lane", ["read", "apply", "destroy"])
def test_long_codebuild_failure_never_resubmits_or_returns_context(monkeypatch, lane):
    state = _accepted("plan" if lane == "read" else lane)
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    marker, meta = _marker(failed=True)
    context = json.dumps({"Cause": "private ExpiredToken" + "z" * 2500, "Error": "States.Timeout"})
    marker.update(steps=[], error=f"codebuild_timed_out_without_result: terminal_context={context}")
    monkeypatch.setattr(poll_done, "get_bounded_json_with_meta", Mock(return_value=(marker, meta)))
    state["probe"] = poll_done.handler(state, None)
    assert state["probe"]["probe_status"] == "terminal"
    assert state["probe"]["error"] == "codebuild_timed_out_without_result"
    assert "private" not in json.dumps(state["probe"])
    assert _route_selected(state, lane) == ("Collect" if lane == "read" else "CollectMutation")
