# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded engine terminal evidence across done markers, collect, and poll_done."""

from __future__ import annotations

import json

import pytest

from src.domain.engine.apply_result import parse_apply_result
from src.domain.engine.failure_details import parse_failure_details
from src.domain.engine.result import derive_error_from_steps, parse_result
from src.core.terminal_evidence import sanitize_captured_output
from src.domain.engine.result import bound_step_metadata
from src.domain.engine.step_terminal import probe_terminal_error, structured_step_failure
from src.services.run_folder import collect, poll_done, write_failure_manifest
from tests.helpers.inner_run_folder_state import collect_task_parameters, resolve_task_parameters
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


_SECRET = "SYNTHFAKESECRET9"


def test_sanitize_hides_labeled_secret_repeated_without_a_label() -> None:
    text = f"password={_SECRET}\nError: Bad request {_SECRET}\n"
    scrubbed = sanitize_captured_output(text)
    assert _SECRET not in scrubbed
    assert "password=***" in scrubbed
    assert "Error: Bad request ***" in scrubbed


def test_derive_error_and_failure_details_agree_on_scrubbed_repeat() -> None:
    output = f"password={_SECRET}\n\nError: Bad request {_SECRET}\n"
    derived = derive_error_from_steps(
        [{"status": "failed", "output": output, "exit_code": 1}]
    )
    details = parse_failure_details(output)
    assert derived is not None
    assert _SECRET not in derived
    assert details is not None
    assert _SECRET not in json.dumps(details)


def test_stale_plan_failure_details_preserve_truthful_summary() -> None:
    text = (
        "Error: Saved plan is stale\n\n"
        "The given plan file can no longer be applied because a new plan was created.\n"
    )
    details = parse_failure_details(text)
    assert details is not None
    assert details["summary"] == "Saved plan is stale"
    assert "no longer be applied" in str(details.get("detail"))
    assert parse_apply_result(text) == {
        "completed": {"create": 0, "update": 0, "delete": 0},
        "operations": [],
    }


def test_malformed_marker_derives_exit_code_not_json_noise() -> None:
    output = '{"scan":"ok"}\n100  6068   0     0 100  6068     0 60720  --:--:-- --:--:-- --:--:-- 61292\n'
    derived = derive_error_from_steps([{"status": "failed", "output": output, "exit_code": 2}])
    assert derived == "step failed with exit code 2"


def test_structured_step_failure_matches_derived_message() -> None:
    step = {
        "step_name": "step-0",
        "status": "failed",
        "exit_code": 1,
        "duration_seconds": 1.0,
        "output": "Error: tofu plan failed\n",
    }
    structured = structured_step_failure(step)
    assert structured == {
        "step_name": "step-0",
        "exit_code": 1,
        "message": "Error: tofu plan failed",
    }
    assert parse_result(
        {"trigger_id": "run", "status": "failed", "steps": [step]},
        "run",
    ).error == "Error: tofu plan failed"


@pytest.fixture
def _poll_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")


def test_poll_done_exposes_structured_step_failure(monkeypatch: pytest.MonkeyPatch, _poll_env: None) -> None:
    step = {
        "step_name": "step-0",
        "status": "failed",
        "exit_code": 1,
        "duration_seconds": 1.0,
        "output": f"password={_SECRET}\n\nError: Bad request {_SECRET}\n",
    }
    marker = {"trigger_id": "run", "status": "failed", "steps": [step], "error": "engine execution failed"}
    fresh_modified = __import__("datetime").datetime.fromtimestamp(
        1_700_000_002, tz=__import__("datetime").timezone.utc
    )
    monkeypatch.setattr(
        poll_done,
        "get_bounded_json_with_meta",
        lambda *_: (marker, {"version_id": "v1", "last_modified": fresh_modified}),
    )
    result = poll_done.handler(
        {
            "exec_id": "run",
            "budget": 1,
            "deadline_at": "2099-01-01T00:00:00Z",
            "attempt": 0,
            "submitted_at": 1_700_000_000.0,
            "done_baseline_version_id": None,
        },
        object(),
    )
    assert result["probe_status"] == "terminal"
    assert _SECRET not in str(result.get("error"))
    step_failure = result.get("step_failure")
    assert isinstance(step_failure, dict)
    assert _SECRET not in json.dumps(step_failure)
    assert step_failure.get("exit_code") == 1


def test_probe_terminal_error_prefers_step_failure_over_generic_marker() -> None:
    message = "Error: Saved plan is stale"
    assert probe_terminal_error(
        error="engine execution failed",
        step_failure={"message": message, "exit_code": 1, "step_name": "step-0"},
    ) == message
    assert probe_terminal_error(
        error="sops_key_expired",
        step_failure={"message": message, "exit_code": 1},
    ) == "sops_key_expired"


def test_poll_done_success_sets_null_step_failure(monkeypatch: pytest.MonkeyPatch, _poll_env: None) -> None:
    step = {
        "step_name": "step-0",
        "status": "succeeded",
        "exit_code": 0,
        "duration_seconds": 1.0,
        "output": "Apply complete!\n",
    }
    marker = {"trigger_id": "run", "status": "succeeded", "steps": [step]}
    fresh_modified = __import__("datetime").datetime.fromtimestamp(
        1_700_000_002, tz=__import__("datetime").timezone.utc
    )
    monkeypatch.setattr(
        poll_done,
        "get_bounded_json_with_meta",
        lambda *_: (marker, {"version_id": "v1", "last_modified": fresh_modified}),
    )
    result = poll_done.handler(
        {
            "exec_id": "run",
            "budget": 1,
            "deadline_at": "2099-01-01T00:00:00Z",
            "attempt": 0,
            "submitted_at": 1_700_000_000.0,
            "done_baseline_version_id": None,
        },
        object(),
    )
    assert result["probe_status"] == "complete"
    assert "step_failure" in result
    assert result["step_failure"] is None


def test_rendered_collect_receives_bounded_step_failure_not_stripped_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded steps omit output; Collect must receive probe step_failure via ASL parameters."""
    submitted_at = 1_700_000_000.0
    exec_id = "run.stale.0"
    step = {
        "step_name": "step-0",
        "status": "failed",
        "exit_code": 1,
        "duration_seconds": 1.0,
        "output": "Error: Saved plan is stale\n",
    }
    probe = {
        "exec_id": exec_id,
        "attempt": 0,
        "submitted_at": submitted_at,
        "succeeded": False,
        "error": "engine execution failed",
        "credential_expired": False,
        "step_failure": structured_step_failure(step),
        "steps": bound_step_metadata([step]),
        "pointers": {"done": f"s3://done/{exec_id}/done"},
        "probe_status": "terminal",
    }
    inner_state = {
        "action": "plan",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "folder": "infra/a",
        "account_id": "123456789012",
        "run_id": "run123",
        "rules_commit": None,
        "rules_tree": None,
        "deadline_at": "2099-01-01T00:00:00Z",
        "step_index": 0,
        "pipeline_plan_focus": False,
        "probe": probe,
    }
    parameters = load_rendered_run_folder_definition("read")["States"]["Collect"]["Parameters"]
    collect_event = resolve_task_parameters(parameters, inner_state)
    assert collect_event["steps"] == probe["steps"]
    assert collect_event["step_failure"] == probe["step_failure"]
    steps_only = dict(collect_event)
    del steps_only["step_failure"]
    assert collect._collect_step_failure(steps_only) is None
    assert (
        probe_terminal_error(
            error=steps_only["error"],
            step_failure=collect._collect_step_failure(steps_only),
        )
        == "engine execution failed"
    )
    persisted: list[dict] = []
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(collect, "publish_execution_pointer", lambda **_kwargs: None)
    monkeypatch.setattr(collect, "put_json_create_only", lambda *_args, **_kwargs: "v1")
    monkeypatch.setattr(
        collect,
        "put_folder_attempt",
        lambda **kwargs: persisted.append(kwargs),
    )
    last_modified = __import__("datetime").datetime(2026, 8, 10, tzinfo=__import__("datetime").timezone.utc)
    plan_metadata, head_object, read_object_bytes = __import__(
        "tests.unit.manifest_fixtures", fromlist=["complete_plan_object_mocks"]
    ).complete_plan_object_mocks(
        execution_id=exec_id,
        repo_name="org/repo",
        run_id="run",
        commit_hash="a" * 40,
        account_id="123456789012",
        folder="infra/a",
        attempt=0,
        last_modified=last_modified,
    )
    monkeypatch.setattr(collect, "head_object", head_object)
    monkeypatch.setattr(collect, "get_object_bytes", read_object_bytes)
    monkeypatch.setattr(collect, "get_bounded_json", lambda *_args, **_kwargs: plan_metadata)
    monkeypatch.setattr(collect, "resolve_run_artifact_layout", lambda **_kwargs: __import__(
        "src.domain.engine.run_artifact_layout", fromlist=["RunArtifactLayout"]
    ).RunArtifactLayout(
        folder_keys=__import__(
            "src.domain.engine.artifact_paths", fromlist=["build_folder_artifact_keys"]
        ).build_folder_artifact_keys(
            repo_name="org/repo", run_id="run123", folder_path="infra/a"
        ),
        pr_number=None,
        pointer_type=None,
    ))
    summary = collect.handler(collect_event, object())
    assert summary["error"] == "Error: Saved plan is stale"
    assert persisted[0]["outcome"]["error"] == "Error: Saved plan is stale"
    mutation_parameters = load_rendered_run_folder_definition("apply")["States"]["CollectMutation"]["Parameters"]
    mutation_event = resolve_task_parameters(
        mutation_parameters,
        {**inner_state, "action": "apply", "source_plan_run_id": "plan-run"},
    )
    assert mutation_event["step_failure"] == probe["step_failure"]
    assert collect_task_parameters(inner_state, mutation=False)["step_failure"] == probe["step_failure"]


def test_collect_surfaces_step_failure_through_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    submitted_at = 1_700_000_000.0
    exec_id = "run.probe.0"
    poll_event = {
        "exec_id": exec_id,
        "attempt": 0,
        "submitted_at": submitted_at,
        "succeeded": False,
        "error": "engine execution failed",
        "credential_expired": False,
        "step_failure": {
            "step_name": "step-0",
            "exit_code": 1,
            "message": "Error: Saved plan is stale",
        },
        "steps": [{"step_name": "step-0", "status": "failed", "exit_code": 1}],
        "pointers": {"done": f"s3://done/{exec_id}/done"},
        "action": "plan",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "folder": "infra/a",
        "account_id": "123456789012",
        "run_id": "run123",
        "rules_commit": None,
        "rules_tree": None,
    }
    persisted: list[dict] = []
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(collect, "publish_execution_pointer", lambda **_kwargs: None)
    monkeypatch.setattr(collect, "put_json_create_only", lambda *_args, **_kwargs: "v1")
    monkeypatch.setattr(
        collect,
        "put_folder_attempt",
        lambda **kwargs: persisted.append(kwargs),
    )
    last_modified = __import__("datetime").datetime(2026, 8, 10, tzinfo=__import__("datetime").timezone.utc)
    plan_metadata, head_object, read_object_bytes = __import__(
        "tests.unit.manifest_fixtures", fromlist=["complete_plan_object_mocks"]
    ).complete_plan_object_mocks(
        execution_id=exec_id,
        repo_name="org/repo",
        run_id="run",
        commit_hash="a" * 40,
        account_id="123456789012",
        folder="infra/a",
        attempt=0,
        last_modified=last_modified,
    )
    monkeypatch.setattr(collect, "head_object", head_object)
    monkeypatch.setattr(collect, "get_object_bytes", read_object_bytes)
    monkeypatch.setattr(collect, "get_bounded_json", lambda *_args, **_kwargs: plan_metadata)
    monkeypatch.setattr(collect, "resolve_run_artifact_layout", lambda **_kwargs: __import__(
        "src.domain.engine.run_artifact_layout", fromlist=["RunArtifactLayout"]
    ).RunArtifactLayout(
        folder_keys=__import__(
            "src.domain.engine.artifact_paths", fromlist=["build_folder_artifact_keys"]
        ).build_folder_artifact_keys(
            repo_name="org/repo", run_id="run123", folder_path="infra/a"
        ),
        pr_number=None,
        pointer_type=None,
    ))
    summary = collect.handler(poll_event, object())
    assert summary["error"] == "Error: Saved plan is stale"
    assert persisted[0]["outcome"]["error"] == "Error: Saved plan is stale"


def test_write_failure_manifest_prefers_probe_step_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "pkg")
    monkeypatch.setattr(write_failure_manifest, "put_json_create_only", lambda *_args, **_kwargs: "v1")
    summary = write_failure_manifest.handler(
        {
            "run_id": "run123",
            "folder": "infra/a",
            "action": "plan",
            "account_id": "123456789012",
            "attempt": 0,
            "rules_commit": None,
            "rules_tree": None,
            "repo_name": "org/repo",
            "commit_hash": "a" * 40,
            "submitted_at": 1_700_000_000.0,
            "probe": {
                "exec_id": "run123.infra/a.0",
                "attempt": 0,
                "submitted_at": 1_700_000_000.0,
                "succeeded": False,
                "error": "engine execution failed",
                "step_failure": {
                    "step_name": "step-0",
                    "exit_code": 1,
                    "message": "Error: Saved plan is stale",
                },
            },
        },
        object(),
    )
    assert summary["error"] == "Error: Saved plan is stale"


def test_collect_step_failure_evidence_uses_bounded_message(monkeypatch: pytest.MonkeyPatch) -> None:
    step = {
        "step_name": "step-0",
        "status": "failed",
        "exit_code": 3,
        "duration_seconds": 1.0,
        "output": "provider value=SHOULD_NOT_SHOW\nError: plan failed\n",
    }
    monkeypatch.setattr(
        collect,
        "get_bounded_json",
        lambda *_args, **_kwargs: {"trigger_id": "e", "status": "failed", "steps": [step]},
    )
    evidence = collect._step_failure_evidence("s3://done/e/done")
    assert "output tail" not in evidence
    assert "SHOULD_NOT_SHOW" not in evidence
    assert "exit_code 3" in evidence
    assert "plan failed" in evidence