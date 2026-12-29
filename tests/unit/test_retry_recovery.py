# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A credential retry changes the engine attempt but keeps the outer folder lock."""
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.execution_id import compose_execution_id
from src.domain.locks import run_lock
from src.platform.aws import run_registry
from src.platform.aws.run_registry import _shared
from src.services.render import handler as render
from src.services.run_folder import persist_retry_attempt, poll_done, write_failure_manifest
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.read_outer_walk import RUN_ID, ReadRun

_FOLDER = "infra/a"
_INITIAL = compose_execution_id(RUN_ID, _FOLDER, 0)
_RETRY = compose_execution_id(RUN_ID, _FOLDER, 1)


@pytest.fixture
def run(monkeypatch, tmp_path):
    simulation = ReadRun(monkeypatch, tmp_path, [_FOLDER])
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(persist_retry_attempt, "put_folder_attempt", Mock())
    return simulation


def _retry(item, *, terminal_read=False):
    if terminal_read:
        accepted = {
            "exec_id": _INITIAL, "attempt": 0, "submitted_at": 1767225600.0,
            "submission_status": "accepted",
        }
        evidence = {
            "result": accepted,
            "probe": {**accepted, "probe_status": "terminal", "succeeded": False, "credential_expired": True},
        }
    else:
        evidence = {"error": {"Error": "CredentialExpiredError"}}
    state = persist_retry_attempt.handler({
        "event": {**item, **evidence},
        "execution_started_at": "2026-01-01T00:00:00Z",
    }, None)
    assert state["attempt"] == 1
    assert item["execution_id"] == _INITIAL
    return state


def _retry_output(item, *, terminal_read=False):
    state = _retry(item, terminal_read=terminal_read)
    # Prepare derives the engine ID from the attempt independently of the Map ID.
    winner = compose_execution_id(state["run_id"], state["folder"], state["attempt"])
    return {"Output": {"exec_id": winner, "succeeded": True, "attempt": 1, "pointers": {}}}


@pytest.fixture(scope="module")
def read_definition():
    return render_read_outer_definition()


@pytest.mark.parametrize("target", ["registry", "github_pr"])
@pytest.mark.parametrize("terminal_read", [False, True])
def test_successful_retry_releases_lock_without_overwriting_winner(
    monkeypatch, run, read_definition, target, terminal_read
):
    monkeypatch.setattr(run, "_child", lambda item: _retry_output(item, terminal_read=terminal_read))
    assert run.start(
        read_definition, action="plan", folders=[_FOLDER],
        notification_target={"type": target, "pr_number": 1},
    ) == "Done"
    assert run.rows[_FOLDER]["execution_id"] == _RETRY
    assert run.rows[_FOLDER]["attempt"] == 1
    assert run.run["status"] == "succeeded"
    assert run.locks == {}
    run_lock.acquire(None, "org/repo", _FOLDER, "next-run", 0, 60)


def _initial_state(action):
    return {
        "run_id": RUN_ID, "repo_name": "org/repo", "folder": _FOLDER,
        "action": action, "execution_id": _INITIAL, "attempt": 0,
        "deadline_at": "2026-01-01T00:10:00Z", "account_id": "123456789012",
        "commit_hash": "a" * 40, "rules_commit": None, "rules_tree": None,
        "source_plan_run_id": "1700000000400.deadbeef",
    }


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_repeated_mutation_render_cannot_release_next_owner(monkeypatch, run, action):
    state = _initial_state(action)
    run.locks[_FOLDER] = _INITIAL
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {})
    outcome = render.handler({
        "normalize_folder_outcome": True,
        "state": {**state, "child_execution": _retry_output(state)},
    }, None)
    event = {
        "run_id": RUN_ID, "action": action, "outcomes": [outcome],
        "webhook_info": {"repo_name": "org/repo", "pr_number": 1, "commit_hash": "a" * 40},
        "settings": {"ssm_openci_tf_github_token": "/token"},
        "notification_target": {"type": "github_pr", "pr_number": 1},
    }
    assert not render.handler(event, None)["execution_failed"]
    assert run.rows[_FOLDER]["execution_id"] == _RETRY
    assert run.locks == {}
    next_owner = compose_execution_id("1700000000401.deadbeef", _FOLDER, 0)
    run_lock.acquire(None, "org/repo", _FOLDER, next_owner, 0, 60)
    render.handler(event, None)
    assert run.locks == {_FOLDER: next_owner}


@pytest.mark.parametrize("action", ["plan", "apply", "destroy"])
@pytest.mark.parametrize("in_flight", [False, True])
def test_deadline_records_the_accepted_retry_in_all_failure_evidence(monkeypatch, run, action, in_flight):
    state = _retry(_initial_state(action))
    if in_flight:
        # Earlier bookkeeping left this original Map ID in the state.
        state["execution_id"] = _INITIAL
    state["result"] = {
        "attempt": 1, "exec_id": _RETRY, "submitted_at": 1767225610.0,
        "submission_status": "accepted",
    }
    state["probe"] = poll_done.handler(state, None)
    assert state["probe"]["probe_status"] == "expired"
    save = Mock()
    record = Mock()
    monkeypatch.setattr(write_failure_manifest, "put_json_create_only", save)
    monkeypatch.setattr(write_failure_manifest, "put_folder_attempt", record)
    summary = write_failure_manifest.handler(state, None)
    manifest = save.call_args.args[2]
    assert _RETRY in manifest["failure_reason"]
    assert manifest["execution_id"] == record.call_args.kwargs["execution_id"] == summary["exec_id"] == _RETRY
    assert manifest["attempt"] == record.call_args.kwargs["attempt"] == summary["attempt"] == 1
    assert manifest["generated_at"] == "2026-01-01T00:00:10Z"
    assert summary["pointers"]["done"] == f"s3://done/{_RETRY}/done"


def test_retry_failing_before_acceptance_has_its_own_execution_id(run):
    state = _retry(_initial_state("apply"))
    state["error"] = {"Error": "CredentialExpiredError"}
    failure = write_failure_manifest.build_failure(state, None)
    assert failure.exec_id == state["execution_id"] == _RETRY
    assert failure.manifest["generated_at"] == "2026-01-01T00:00:00Z"


@pytest.mark.parametrize(("first_drift", "aggregate"), [(True, True), (False, None), (None, None)])
def test_later_retry_timeout_replays_original_step_and_preserves_drift(monkeypatch, first_drift, aggregate):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setattr(write_failure_manifest, "put_json_create_only", Mock())
    table = Mock()
    table.name = "registry"
    transact = Mock()
    update = Mock()
    monkeypatch.setattr(_shared, "_table", lambda: table)
    monkeypatch.setattr(_shared, "transact_write_items", transact)
    monkeypatch.setattr(run_registry, "update_run_status", update)

    item = {**_initial_state("drift"), "step_index": 1}
    retry = _retry(item)
    assert retry["step_index"] == 1
    original = transact.call_args.kwargs["transact_items"][0]["Put"]["Item"]
    retry["result"] = {
        "attempt": 1, "exec_id": _RETRY, "submitted_at": 1767225610.0,
        "submission_status": "accepted",
    }
    retry["probe"] = poll_done.handler(retry, None)
    assert retry["probe"]["probe_status"] == "expired"
    write_failure_manifest.handler(retry, None)
    timeout = transact.call_args.kwargs["transact_items"][0]["Put"]["Item"]

    # The outer catch replays the original Map input, without the child's output.
    caught = render.handler({"normalize_folder_outcome": True, "state": item}, None)
    first = {
        "folder": "infra/b", "execution_id": compose_execution_id(RUN_ID, "infra/b", 0),
        "account_id": item["account_id"], "attempt": 0, "step_index": 0, "succeeded": True,
    }
    if first_drift is not None:
        first["drift_detected"] = first_drift
    # Attempt zero already exists. Exercise the registry's real replay comparison.
    transact.side_effect = [
        None,
        ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems"),
    ]
    table.get_item.return_value = {"Item": original}
    render._update_run_registry(item, [first, caught], "drift")

    update.assert_called_once_with(RUN_ID, "failed", drift_detected=aggregate)
    assert (original["attempt"], timeout["attempt"]) == (0, 1)
    assert original["step_index"] == timeout["step_index"] == 2
