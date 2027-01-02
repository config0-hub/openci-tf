# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Comments on one pull request from the first progress note to the result, through the real client."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError

from src.domain.config.pipeline import Pipeline, Step, canonical_pipeline_sha256
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.github.comment_object_id import (
    comment_type_for_action,
    find_read_run_marker,
    format_read_run_marker,
    legacy_opaque_tag,
)
from src.platform.aws import run_registry
from src.platform.aws.run_registry import pipeline_aggregate
from src.services.render import handler as render
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub
from tests.helpers.pull_request_flow import PullRequestFlow

_TOKEN = "sample-clone-token"
_RUN = "1787000000000.abc12345"
_OTHER_RUN = "1787000000001.abc12346"
_ACCOUNT = "123456789012"
_PLAN = "Plan: 1 to add, 0 to change, 0 to destroy."


def _assert_preview_has_no_operational_advice(body: str) -> None:
    assert "**Next:**" not in body
    assert "comment `tf " not in body
    assert not re.findall(r"`(tf (?:apply|destroy) [^`]+)`", body)


def _blocked_folder_rows(table: str) -> int:
    """Count skip-list rows still waiting on the holder."""
    return sum(
        1
        for line in table.splitlines()
        if line.startswith("| `infra/") and "⏭️" in line
    )


def _managed_slot(body: str, slot: str) -> bool:
    return body.rstrip().endswith(f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::{slot} -->")


def _comment_type(action: str) -> str:
    return comment_type_for_action(action)


def _skip_notices(bodies: list[str], folder: str, *, action: str = "plan") -> list[str]:
    kind = _comment_type(action)
    return [body for body in bodies if _managed_slot(body, f"{kind}:./skipped/{folder}")]


def _folder_results(bodies: list[str], folder: str, *, action: str = "plan") -> list[str]:
    kind = _comment_type(action)
    return [body for body in bodies if _managed_slot(body, f"{kind}:{folder}")]


def _skip_lists(bodies: list[str], *, action: str = "plan") -> list[str]:
    kind = _comment_type(action)
    return [body for body in bodies if _managed_slot(body, f"{kind}:./skipped")]


def _multi_folder_lists(bodies: list[str], *, action: str = "plan") -> list[str]:
    kind = _comment_type(action)
    return [body for body in bodies if _managed_slot(body, f"{kind}:all")]


def _table_lists_with_busy_markers(bodies: list[str]) -> list[str]:
    return [body for body in bodies if "| Folder |" in body and ("⏭️ blocked" in body or "✅" in body)]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.setattr(render, "get_github_token", lambda _path: _TOKEN)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda *_, **__: None)
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN})
    return FakeGitHub(monkeypatch, pat=_TOKEN)


def _event(action: str, run_id: str = _RUN, **fields: Any) -> dict[str, Any]:
    command = {"plan_destroy": "plan --destroy"}.get(action, action)
    webhook = {
        "repo_name": REPO, "pr_number": PR_NUMBER, "commit_hash": HEAD_SHA,
        "comment_body": f"tf {command} infra/a,infra/b", "requested_by": "alice",
    }
    return {
        "action": action, "run_id": run_id, "folders": ["infra/a", "infra/b"], "webhook_info": webhook,
        "settings": {"ssm_openci_tf_github_token": "/sample/token"},
        "execution_arn": f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf:{run_id}",
        **fields,
    }


def _start(action: str, run_id: str = _RUN, folders: tuple[str, ...] = ("infra/a", "infra/b"), **fields: Any) -> None:
    items = [{"folder": folder, "account_id": _ACCOUNT} for folder in folders]
    render.handler(_event(action, run_id, placeholder=True, map_items=items, skipped=[], **fields), None)


def _stop(action: str, failed_step: str = "RunFolders", run_id: str = _RUN, **fields: Any) -> None:
    render.handler(_event(action, run_id, pipeline_failure={"failed_step": failed_step}, **fields), None)


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "drift", "report", "apply", "destroy"])
def test_a_stopped_run_leaves_no_pending_comment(github: FakeGitHub, action: str) -> None:
    _start(action)
    # An apply or destroy has one comment for the whole run.
    assert len(github.bodies("pat-owner")) == (1 if action in {"apply", "destroy"} else 3)

    _stop(action)

    [body] = github.bodies("pat-owner")
    assert "openci-tf run failed at RunFolders" in body


def test_a_stopped_pipeline_preview_leaves_no_pending_comment(github: FakeGitHub) -> None:
    _start("plan", pipeline_plan_focus=True)
    assert len(github.bodies("pat-owner")) == 1

    _stop("plan", pipeline_plan_focus=True)

    [body] = github.bodies("pat-owner")
    assert "openci-tf run failed at RunFolders" in body


def test_cleanup_keeps_results_other_runs_and_people(github: FakeGitHub) -> None:
    _start("plan", _OTHER_RUN, folders=("infra/b",))
    other = github.bodies("pat-owner")
    person = github.add_comment("alice", f"⏳ quoting `{_RUN}`")

    _stop("plan")

    assert all(body in github.bodies("pat-owner") for body in other)
    assert person in github.comments


def test_results_replace_the_pending_comments(github: FakeGitHub) -> None:
    _start("plan")
    outcomes = [
        {"folder": folder, "account_id": _ACCOUNT, "execution_id": "run.child", "status": "succeeded", "succeeded": True}
        for folder in ("infra/a", "infra/b")
    ]
    render.handler(_event("plan", outcomes=outcomes, skipped=[]), None)

    bodies = github.bodies("pat-owner")
    assert len(bodies) == 3
    assert not any("⏳" in body for body in bodies)
    first, second, listed = bodies
    assert _folder_results([first], "infra/a") and "**1 to add**" in first
    assert _folder_results([second], "infra/b")
    assert listed.startswith("## Plan of 2 folders: ") and "| Folder |" in listed
    for body, slot in zip(bodies, ("infra/a", "infra/b", "all")):
        assert "**Command:** `tf plan infra/a,infra/b` · **Commit:** `aaaaaaa`\nRequested by alice." in body
        # The next run finds and replaces the comment by its last line.
        assert body.endswith(f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::plan:{slot} -->")


def _registry(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], run: dict[str, Any] | None = None) -> None:
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    by_folder = {row["folder"]: row for row in rows}
    monkeypatch.setattr(run_registry, "list_folder_records", lambda _run: rows)
    monkeypatch.setattr(run_registry, "get_folder_record", lambda _run, folder: by_folder.get(folder))
    monkeypatch.setattr(run_registry, "get_run_review_only", lambda _run: {})
    monkeypatch.setattr(run_registry, "get_run_busy_folder", lambda _run: {})
    monkeypatch.setattr(run_registry, "get_run", lambda _run: run or {})
    monkeypatch.setattr(run_registry, "get_folder_submission", lambda *_: None)
    monkeypatch.setattr(render, "_update_run_registry", lambda *_, **__: None)


_FAILED_ROW = {
    "folder": "infra/a", "status": "failed", "execution_id": "run.child", "attempt": 0,
    "outcome": {"error": "the real cause", "succeeded": False},
    "failure_details": {"stage": "apply", "summary": "Sample provider error", "file": "main.tf", "line": 3},
    "apply_result": {
        "completed": {"create": 1, "update": 0, "delete": 0},
        "operations": [{"address": "test_thing.b", "action": "create", "status": "uncertain"}],
    },
}


def test_a_failed_apply_ends_in_one_result_with_recorded_evidence(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(monkeypatch, [_FAILED_ROW])
    _start("apply")
    event = _event("apply")
    event["webhook_info"] |= {"comment_body": "tf apply confirm sample-token", "confirmed_by": "bob"}
    render.handler({**event, "requested_comment_body": "tf apply infra/a,infra/b",
                    "pipeline_failure": {"failed_step": "RunFoldersSequential"}}, None)

    [body] = github.bodies("pat-owner")
    assert body.startswith("## Apply failed ❌: 2 folders\n")
    assert "**Completed before it stopped:** 1 created, 0 updated, 0 deleted." in body
    assert "- `test_thing.b`: create started, with no result recorded" in body
    assert "**Error during apply:** `Sample provider error`" in body and "**Where:** `main.tf` line 3" in body
    assert "| `infra/a` |" in body and "2 folders" in body
    assert "Requested by alice. Confirmed by bob." in body
    assert "@alice" not in body and "@bob" not in body and "sample-token" not in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_the_guide_shows_the_comment_of_a_failed_folder(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Nothing vouches for the manifest and the build address in this row, so neither is linked."""
    summary = "creating EC2 VPC: limit exceeded"
    _registry(monkeypatch, [{
        **_FAILED_ROW, "folder": "infra/vpc", "account_id": _ACCOUNT,
        "manifest_s3_uri": "s3://tmp/run/manifest.json", "codebuild_url": "https://console.example.test/build",
        "failure_details": {"stage": "apply", "summary": summary, "file": "main.tf", "line": 19, "address": "aws_vpc.main"},
        "apply_result": {
            "completed": {"create": 1, "update": 0, "delete": 0},
            "operations": [{"address": "aws_vpc.main", "action": "create", "status": "failed"}],
        },
    }])
    event = _event(action, folders=["infra/vpc"], requested_comment_body=f"tf {action} infra/vpc",
                   pipeline_failure={"failed_step": "RunFoldersSequential"})
    event["webhook_info"] |= {
        "commit_hash": "a" * 40, "comment_body": f"tf {action} confirm 0a1b2c3d",
        "requested_by": "sample-requester", "confirmed_by": "sample-confirmer",
    }
    render.handler(event, None)

    [body] = github.bodies("pat-owner")
    assert "openci-tf stopped while the folders ran." in body
    assert "**Completed before it stopped:** 1 created, 0 updated, 0 deleted." in body
    assert summary in body
    assert "openci-tf did not roll anything back" in body
    assert "**Next:**" not in body
    assert body.startswith(f"## {action.title()} failed ❌: `infra/vpc`\n")
    assert "[Step Functions execution](https://console.aws.amazon.com/states/" in body
    assert f"- Run ID: `{_RUN}`" in body
    assert f"- Target account: `{_ACCOUNT}`" in body
    for absent in ("console.example.test", "CodeBuild", "manifest.json", f"{action}.out"):
        assert absent not in body


def test_a_failed_child_shows_the_cause_from_its_row(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    row = {key: value for key, value in _FAILED_ROW.items() if key not in {"failure_details", "apply_result"}}
    _registry(monkeypatch, [row])
    outcome = {"folder": "infra/a", "account_id": _ACCOUNT, "execution_id": "outer.child",
               "status": "infrastructure_error", "succeeded": False, "error": "nested execution failed"}
    render.handler(_event("plan", outcomes=[outcome], skipped=[]), None)

    [body] = github.bodies("pat-owner")
    assert "❌" in body and "failed" in body.lower() and "`infra/a`" in body
    assert "the real cause" in body and "nested execution failed" not in body


_LOST_SUBMISSION_MESSAGE = (
    "Connection was closed before we received a valid response from endpoint"
)


@pytest.mark.parametrize("action", ["plan", "drift", "report"])
def test_read_lane_lost_submission_shows_recorded_cause_not_nested(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    row = {
        "folder": "infra/a",
        "status": "failed",
        "execution_id": "run.child",
        "attempt": 0,
        "outcome": {"succeeded": False, "error": _LOST_SUBMISSION_MESSAGE},
    }
    _registry(monkeypatch, [row])
    outcome = {
        "folder": "infra/a",
        "account_id": _ACCOUNT,
        "execution_id": "run.child",
        "attempt": 0,
        "status": "infrastructure_error",
        "succeeded": False,
        "error": "nested execution failed",
    }
    render.handler(_event(action, outcomes=[outcome], skipped=[]), None)

    [body] = github.bodies("pat-owner")
    assert _LOST_SUBMISSION_MESSAGE in body
    assert "nested execution failed" not in body
    assert "result unknown" not in body.splitlines()[0]


def test_read_lane_unknown_registry_row_still_replaces_nested_error(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = "engine submission outcome unknown"
    row = {
        "folder": "infra/a",
        "status": "unknown",
        "execution_id": "run.child",
        "attempt": 0,
        "outcome": {"status": "unknown", "error": message},
    }
    _registry(monkeypatch, [row])
    outcome = {
        "folder": "infra/a",
        "account_id": _ACCOUNT,
        "execution_id": "run.child",
        "attempt": 0,
        "status": "infrastructure_error",
        "succeeded": False,
        "error": "nested execution failed",
    }
    render._load_folder_evidence(_event("report"), [outcome], "report")
    assert outcome["error"] == message


def test_a_recorded_failure_never_marks_a_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, [{**_FAILED_ROW, "manifest_sha256": "1" * 64}])
    outcome = {"folder": "infra/a", "execution_id": "run.child", "succeeded": True, "manifest_sha256": "2" * 64}
    render._load_folder_evidence(_event("apply"), [outcome], "apply")
    assert "failure_details" not in outcome and "apply_result" not in outcome


def test_configuration_stop_shows_the_recorded_reason(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, [], {"failure": {"stage": "resolve", "summary": "unknown folder: infra/z"}})
    outcome = {"folder": "config", "status": "infrastructure_error", "error": "configuration resolution failed"}
    render.handler(_event("plan", outcomes=[outcome], skipped=[], config_resolution_failed=True), None)

    [body] = github.bodies("pat-owner")
    assert body.startswith("### ❌ openci-tf configuration error\n")
    assert "unknown folder: infra/z" in body


def test_a_registry_outage_still_posts_the_failure(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, [])

    def unreachable(*_: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://registry.example.test")

    monkeypatch.setattr(run_registry, "list_folder_records", unreachable)
    monkeypatch.setattr(run_registry, "get_run", unreachable)
    _stop("apply", "RunFoldersSequential")

    [body] = github.bodies("pat-owner")
    assert body.startswith("## Apply result unknown ❔: 2 folders\n")
    assert "The recorded results could not be read, so what changed is unknown." in body


@pytest.mark.parametrize("action", ["report", "plan"])
def test_cleanup_does_not_need_the_folder_names(github: FakeGitHub, action: str) -> None:
    """A report and an automatic plan name no folders, and the registry may hold no rows."""
    _start(action)
    assert len(github.bodies("pat-owner")) == 3

    _stop(action, folders=[])

    [body] = github.bodies("pat-owner")
    assert "openci-tf run failed at RunFolders" in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_registry_outage_does_not_hide_a_finished_mutation(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _registry(monkeypatch, [])

    def unreachable(*_: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://registry.example.test")

    monkeypatch.setattr(run_registry, "get_folder_record", unreachable)
    monkeypatch.setattr(render, "_verified_manifest", lambda *_, **__: None)
    released: list[str] = []
    monkeypatch.setattr(render.run_lock, "release", lambda *args, **_: released.append("lock"))
    outcome = {"folder": "infra/a", "account_id": _ACCOUNT, "execution_id": "run.child", "status": "succeeded",
               "succeeded": True, "manifest_sha256": "1" * 64}
    render.handler(_event(action, folders=["infra/a"], outcomes=[outcome], skipped=[]), None)

    bodies = github.bodies("pat-owner")
    assert any(body.startswith(f"## {action.title()} succeeded ✅") and "`infra/a`" in body for body in bodies)
    assert any("Its totals were not recorded." in body for body in bodies)
    assert released


def test_a_registry_outage_still_stops_a_plan_whose_checks_are_required(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(monkeypatch, [])

    def unreachable(*_: Any) -> None:
        raise EndpointConnectionError(endpoint_url="https://registry.example.test")

    monkeypatch.setattr(run_registry, "get_folder_record", unreachable)
    outcome = {"folder": "infra/a", "execution_id": "run.child", "succeeded": True, "manifest_sha256": "1" * 64}
    with pytest.raises(EndpointConnectionError):
        render._load_folder_evidence(_event("plan"), [outcome], "plan")


def test_shown_evidence_is_not_written_back_to_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.platform.aws.run_registry import _shared

    _registry(monkeypatch, [_FAILED_ROW])
    outcome = {"folder": "infra/a", "execution_id": "run.child", "status": "infrastructure_error",
               "succeeded": False, "error": "nested execution failed"}
    render._load_folder_evidence(_event("apply"), [outcome], "apply")
    assert outcome["failure_details"] and outcome["apply_result"]
    assert _shared._bound_outcome(outcome) == {"succeeded": False, "error": "the real cause"}


# Later runs must not take away or contradict what an earlier run reported

_PIPELINE_SHA = canonical_pipeline_sha256(Pipeline("core", (Step(("infra/a",)), Step(("infra/b", "infra/c")))))


def _failed_row(folder: str) -> dict[str, Any]:
    return {**_FAILED_ROW, "folder": folder,
            "failure_details": {"stage": "apply", "summary": f"sample error in {folder}"}}


def _rows_by_run(monkeypatch: pytest.MonkeyPatch, rows: dict[str, list[dict[str, Any]]]) -> None:
    _registry(monkeypatch, [])
    monkeypatch.setattr(run_registry, "list_folder_records", lambda run: rows.get(run, []))


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("later", ["plan", "apply", "destroy"])
def test_a_later_failure_keeps_a_partial_mutation(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str, later: str
) -> None:
    _rows_by_run(monkeypatch, {_RUN: [_failed_row("infra/a")], _OTHER_RUN: [_failed_row("infra/b")]})
    _stop(action, "RunFoldersSequential", folders=["infra/a"])
    [partial] = github.bodies("pat-owner")
    _stop(later, "RunFolders", run_id=_OTHER_RUN, folders=["infra/b"])

    bodies = github.bodies("pat-owner")
    assert len(bodies) == 2 and bodies[0] == partial
    assert "1 created, 0 updated, 0 deleted" in partial


def test_a_replayed_mutation_failure_leaves_one_comment_without_its_token(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rows_by_run(monkeypatch, {_RUN: [_failed_row("infra/a")]})
    _start("apply", _OTHER_RUN, folders=("infra/c",))
    others = github.bodies("pat-owner")
    _start("apply", folders=("infra/a",))
    for _ in range(2):
        event = _event("apply", folders=["infra/a"], pipeline_failure={"failed_step": "RunFoldersSequential"},
                       requested_comment_body="tf apply infra/a")
        event["webhook_info"]["comment_body"] = "tf apply confirm deadbeef"
        render.handler(event, None)

    bodies = github.bodies("pat-owner")
    assert sum("sample error in infra/a" in body for body in bodies) == 1
    assert not any("deadbeef" in body for body in bodies)
    assert not any("⏳" in body and f"`{_RUN}`" in body for body in bodies)
    # The progress of the other apply on its own folder stays.
    assert others[0] in bodies


def test_read_failures_replace_each_other_and_keep_an_older_shared_mutation_failure(github: FakeGitHub) -> None:
    tag = legacy_opaque_tag(REPO, PR_NUMBER, "pipeline-failure")
    older = f"failed\n\n## openci-tf command\n\n**Requested command:** `tf apply infra/a`\n\n#{tag}"
    github.add_comment("pat-owner", older)
    _stop("plan")
    _stop("plan", run_id=_OTHER_RUN)

    bodies = github.bodies("pat-owner")
    assert len(bodies) == 2 and bodies[0] == older
    assert _OTHER_RUN in bodies[1]


def _busy(folder: str, holder: str | None = None) -> dict[str, Any]:
    """Resolution adds the run that held the lock, when the lock names one."""
    known = {"holder_run_id": holder} if holder else {}
    return {"folder": folder, "account_id": _ACCOUNT, "status": "in_progress",
            "reply": "Run already in progress (exec other).", **known}


def _done(folder: str) -> dict[str, Any]:
    return {"folder": folder, "account_id": _ACCOUNT, "execution_id": "run.child", "status": "succeeded", "succeeded": True}


def _finish(action: str, run_id: str, done: tuple[str, ...], busy: tuple[str, ...] = (), **fields: Any) -> None:
    render.handler(_event(action, run_id, folders=[*done, *busy], outcomes=[_done(folder) for folder in done],
                          skipped=[_busy(folder) for folder in busy], **fields), None)


def _start_partly(action: str, run_id: str, started: tuple[str, ...], busy: tuple[str, ...]) -> None:
    render.handler(_event(action, run_id, folders=[*started, *busy], placeholder=True,
                          map_items=[{"folder": folder, "account_id": _ACCOUNT} for folder in started],
                          skipped=[_busy(folder) for folder in busy]), None)


@pytest.mark.parametrize("started", [(), ("infra/c",)])
@pytest.mark.parametrize("busy", [("infra/a",), ("infra/a", "infra/b")])
@pytest.mark.parametrize("action", ["plan", "report"])
def test_a_busy_run_keeps_the_progress_and_the_result_of_the_owner(
    github: FakeGitHub, action: str, started: tuple[str, ...], busy: tuple[str, ...]
) -> None:
    _start(action)
    progress = github.bodies("pat-owner")
    assert len(progress) == 3
    _start_partly(action, _OTHER_RUN, started, busy)
    _finish(action, _OTHER_RUN, started, busy)

    bodies = github.bodies("pat-owner")
    assert all(body in bodies for body in progress)
    assert len(_skip_notices(bodies, "infra/a", action=action)) == 1

    _finish(action, _RUN, ("infra/a", "infra/b"))
    results = [body for body in github.bodies("pat-owner") if "1 to add" in body]
    # The result answers the notices about this commit. What the other run says of its own folder stays.
    assert not _skip_notices(github.bodies("pat-owner"), "infra/a", action=action)
    if started:
        assert any("infra/c" in body for body in github.bodies("pat-owner"))
    assert not any("Skipped folders have no result" in body for body in github.bodies("pat-owner"))
    assert not any("⏳" in body for body in github.bodies("pat-owner"))

    _start_partly(action, _OTHER_RUN, started, busy)
    _finish(action, _OTHER_RUN, started, busy)
    kept = github.bodies("pat-owner")
    assert all(body in kept for body in results if "`infra/c`" not in body)
    assert len(_skip_notices(kept, "infra/a", action=action)) == 1


@pytest.mark.parametrize("repeats", [1, 2], ids=["once", "replayed"])
@pytest.mark.parametrize("action", ["plan", "plan_destroy", "report"])
def test_a_result_retires_only_the_skip_notices_that_it_answers(github: FakeGitHub, action: str, repeats: int) -> None:
    newer = {**_event(action)["webhook_info"], "commit_hash": "c" * 40}
    _start(action, folders=("infra/a",))
    _finish(action, _OTHER_RUN, (), ("infra/a",))
    _finish("drift", _OTHER_RUN, (), ("infra/a",))
    _finish(action, _OTHER_RUN, (), ("infra/b",))
    for _ in range(repeats):
        _finish(action, _RUN, ("infra/a",))
    bodies = github.bodies("pat-owner")
    assert len(_skip_notices(bodies, "infra/a", action="drift")) == 1
    assert _skip_notices(bodies, "infra/b", action=action)

    # This commit has no result yet, so its notice is the only thing that says so.
    _finish(action, _OTHER_RUN, (), ("infra/a",), webhook_info=newer)
    _finish(action, _RUN, ("infra/a",))
    assert len([body for body in _skip_notices(github.bodies("pat-owner"), "infra/a", action=action) if "`ccccccc`" in body]) == 1


def test_a_failed_result_retires_the_notice_too(github: FakeGitHub) -> None:
    _start("plan", folders=("infra/a",))
    _finish("plan", _OTHER_RUN, (), ("infra/a",))
    failed = {**_done("infra/a"), "status": "failed", "succeeded": False, "error": "sample"}
    render.handler(_event("plan", folders=["infra/a"], outcomes=[failed], skipped=[]), None)
    [body] = github.bodies("pat-owner")
    assert "❌" in body and "failed" in body.lower() and _folder_results([body], "infra/a")


def test_a_shared_skip_list_stays_while_it_names_an_open_folder(github: FakeGitHub) -> None:
    _finish("plan", _OTHER_RUN, (), ("infra/a", "infra/b"))
    _finish("plan", _RUN, ("infra/a",))
    [listed] = _skip_lists(github.bodies("pat-owner"))
    assert "`infra/a`" in listed and "✅" in listed.split("infra/a", 1)[1].split("\n", 1)[0]
    assert "`infra/b`" in listed and "⏭️ blocked" in listed
    assert "tf plan" not in listed.partition("**Command:**")[0]

    _finish("plan", _RUN, ("infra/b",))
    posted = github.bodies("pat-owner")
    assert not _skip_lists(posted)
    assert _folder_results(posted, "infra/a", action="plan")
    assert _folder_results(posted, "infra/b", action="plan")


def _names(bodies: list[str], folder: str) -> list[str]:
    return [body for body in bodies if f"./skipped/{folder} -->" in body]


def _command(run_id: str, comment_id: int, **fields: Any) -> dict[str, Any]:
    return {"webhook_info": {**_event("plan", run_id)["webhook_info"], "comment_id": comment_id, **fields}}


@pytest.mark.parametrize("command", [False, True], ids=["automatic", "commented"])
@pytest.mark.parametrize("holder_first", [False, True], ids=["holder-last", "holder-first"])
@pytest.mark.parametrize("action", ["plan", "plan_destroy", "drift"])
def test_a_skip_is_answered_in_either_order(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str, holder_first: bool, command: bool
) -> None:
    """Run A holds infra/a. Run B starts infra/c and skips infra/a. Either run can end first."""
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN, "destroy.plan.out": _PLAN})
    _start(action, folders=("infra/a",))
    asked = _command(_OTHER_RUN, github.add_comment("alice", "tf plan infra/a,infra/c")) if command else {}
    items = [{"folder": "infra/c", "account_id": _ACCOUNT}]
    render.handler(_event(action, _OTHER_RUN, folders=["infra/c", "infra/a"], placeholder=True, map_items=items,
                          skipped=[_busy("infra/a")], **asked), None)
    ends = [lambda: _finish(action, _RUN, ("infra/a",)),
            lambda: _finish(action, _OTHER_RUN, ("infra/c",), ("infra/a",), **asked)]
    for end in ends if holder_first else reversed(ends):
        end()
    posted = github.bodies("pat-owner")

    assert not _names(posted, "infra/a") and not any("⏳" in body for body in posted)
    assert _folder_results(posted, "infra/a", action=action)
    assert _folder_results(posted, "infra/c", action=action)
    skip_lists = _skip_lists(posted, action=action)
    if skip_lists:
        table_top = skip_lists[0].split("<details>", 1)[0]
        a_row = next(
            (line for line in table_top.splitlines() if line.startswith("|") and "`infra/a`" in line),
            "",
        )
        assert a_row
        assert "⏭️ blocked" not in a_row
        if action == "drift":
            # Holder finished without a verified drift_detected boolean; plan text alone must not show clean or drift.
            assert "❔" in a_row
            assert "✅ clean" not in a_row
            assert "❌ drift" not in a_row
            assert "issuecomment-" in a_row
        else:
            assert "✅" in a_row
    assert "no result" not in "\n".join(posted)
    if action != "drift":
        assert any("1 to add" in body and _folder_results([body], "infra/c", action=action) for body in posted)


def _infra_a_row_in_skip_table(posted: list[str], action: str) -> str:
    skip_lists = _skip_lists(posted, action=action)
    assert skip_lists, "expected a shared skip summary while drift cases refresh the table"
    table_top = skip_lists[0].split("<details>", 1)[0]
    a_row = next(
        (line for line in table_top.splitlines() if line.startswith("|") and "`infra/a`" in line),
        "",
    )
    assert a_row
    return a_row


def _run_skip_holder_order_scenario(
    github: FakeGitHub,
    action: str,
    holder_first: bool,
    command: bool,
    *,
    holder_extra: dict[str, Any] | None = None,
) -> list[str]:
    asked = _command(_OTHER_RUN, github.add_comment("alice", "tf plan infra/a,infra/c")) if command else {}
    items = [{"folder": "infra/c", "account_id": _ACCOUNT}]
    render.handler(
        _event(
            action,
            _OTHER_RUN,
            folders=["infra/c", "infra/a"],
            placeholder=True,
            map_items=items,
            skipped=[_busy("infra/a")],
            **asked,
        ),
        None,
    )

    def finish_holder() -> None:
        outcome = {**_done("infra/a"), **(holder_extra or {})}
        render.handler(
            _event(action, _RUN, folders=["infra/a"], outcomes=[outcome], skipped=[]),
            None,
        )

    def finish_skip_run() -> None:
        _finish(action, _OTHER_RUN, ("infra/c",), ("infra/a",), **asked)

    ends = [finish_holder, finish_skip_run] if holder_first else [finish_skip_run, finish_holder]
    for end in ends:
        end()
    return github.bodies("pat-owner")


@pytest.mark.parametrize("command", [False, True], ids=["automatic", "commented"])
@pytest.mark.parametrize("holder_first", [False, True], ids=["holder-last", "holder-first"])
@pytest.mark.parametrize(
    ("holder_extra", "plan_cell"),
    [
        ({"drift_detected": True}, "❌ drift"),
        ({"drift_detected": False}, "✅ clean"),
    ],
    ids=["verified-drift", "verified-clean"],
)
def test_a_skip_drift_summary_uses_verified_drift_detected_not_plan_text(
    github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    holder_first: bool,
    command: bool,
    holder_extra: dict[str, Any],
    plan_cell: str,
) -> None:
    zero_plan = "Plan: 0 to add, 0 to change, 0 to destroy."
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": zero_plan})
    _start("drift", folders=("infra/a",))
    posted = _run_skip_holder_order_scenario(
        github, "drift", holder_first, command, holder_extra=holder_extra
    )
    assert not _names(posted, "infra/a") and not any("⏳" in body for body in posted)
    a_row = _infra_a_row_in_skip_table(posted, "drift")
    assert "⏭️ blocked" not in a_row
    assert plan_cell in a_row
    assert "issuecomment-" in a_row
    if holder_extra["drift_detected"] is True:
        assert "✅ clean" not in a_row
    else:
        assert "❌ drift" not in a_row


@pytest.mark.parametrize("holder", [
    {"action": "plan_destroy"}, {"action": "drift"},
    {"webhook_info": {**_event("plan")["webhook_info"], "commit_hash": "c" * 40}},
], ids=["other-destroy-plan", "other-drift", "other-commit"])
def test_a_result_of_something_else_does_not_answer_the_skip(github: FakeGitHub, holder: dict[str, Any]) -> None:
    fields = dict(holder)
    action = fields.pop("action", "plan")
    _start_partly("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    _finish(action, _RUN, ("infra/a",), **fields)
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))

    posted = github.bodies("pat-owner")
    assert len(_names(posted, "infra/a")) == 1
    assert any("Another run holds this folder" in body for body in posted)


def _skip(action: str, started: tuple[str, ...], skipped: list[dict[str, Any]], *, placeholder: bool, **fields: Any) -> None:
    """The first comment or the end of run B, which has no command, as the state machine calls them."""
    event = _event(action, _OTHER_RUN, folders=[*started, *(item["folder"] for item in skipped)], skipped=skipped,
                   affected_flag=True, **fields)
    event["webhook_info"] = {key: value for key, value in event["webhook_info"].items() if key != "comment_body"}
    part = {"placeholder": True, "map_items": [{"folder": folder, "account_id": _ACCOUNT} for folder in started]} if placeholder else {
        "outcomes": [_done(folder) for folder in started]}
    render.handler({**event, **part}, None)


@pytest.mark.parametrize("started", [(), ("infra/c",)], ids=["all-busy", "mixed"])
@pytest.mark.parametrize("held", [("infra/a",), ("infra/a", "infra/b")], ids=["one", "two"])
@pytest.mark.parametrize("action", ["plan", "plan_destroy", "drift", "report"])
@pytest.mark.parametrize("moment", ["before-the-list", "after-the-list", "after-the-end"])
def test_the_result_of_the_holder_answers_an_automatic_skip_at_any_moment(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, moment: str, action: str, held: tuple[str, ...],
    started: tuple[str, ...]
) -> None:
    """Run B was refused the folders of run A. Run A then ends at any point of run B."""
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN, "destroy.plan.out": _PLAN})
    _start(action, folders=held)
    skipped = [_busy(folder, _RUN) for folder in held]
    ends = {"before-the-list": 0, "after-the-list": 1, "after-the-end": 2}[moment]
    for number, call in enumerate((
        lambda: _skip(action, started, skipped, placeholder=True), lambda: _skip(action, started, skipped, placeholder=False),
        lambda: None,
    )):
        if number == ends:
            _finish(action, _RUN, held)
        call()

    posted = github.bodies("pat-owner")
    assert not any(_names(posted, folder) for folder in held) and not any("⏳" in body for body in posted)
    assert not any("Another run holds this folder" in body for body in posted)
    for folder in held:
        assert _folder_results(posted, folder, action=action) or any(
            folder in body and _managed_slot(body, f"{_comment_type(action)}:all") for body in posted
        )
    if started and len(held) > 1:
        assert _skip_lists(posted, action=action) or _multi_folder_lists(posted, action=action)


def test_only_the_holder_can_answer_with_an_earlier_result(github: FakeGitHub) -> None:
    """A result that run B did not wait for says nothing about the run that holds the folder now."""
    _finish("plan", _RUN, ("infra/a",))
    skipped = [_busy("infra/a", "1787000000002.abc12347"), _busy("infra/b", _RUN)]
    for placeholder in (True, False):
        _skip("plan", ("infra/c",), skipped, placeholder=placeholder)
    posted = github.bodies("pat-owner")
    assert len(_names(posted, "infra/a")) == 1 and len(_names(posted, "infra/b")) == 1
    assert len(_skip_lists(posted)) == 1 and "⏭️ blocked" in _skip_lists(posted)[0]


def test_a_command_after_the_result_of_the_holder_is_not_answered_by_it(github: FakeGitHub) -> None:
    """The holder posts first and releases the folder after that. The command asked for a newer plan."""
    _finish("plan", _RUN, ("infra/a",))
    asked = _command(_OTHER_RUN, github.add_comment("alice", "tf plan infra/a"))
    render.handler(_event("plan", _OTHER_RUN, folders=["infra/a"], outcomes=[], skipped=[_busy("infra/a", _RUN)], **asked), None)
    assert len(_names(github.bodies("pat-owner"), "infra/a")) == 1


@pytest.mark.parametrize("holder_first", [False, True], ids=["holder-last", "holder-first"])
@pytest.mark.parametrize("action", ["plan", "drift", "report"])
def test_a_commit_with_the_same_short_name_is_another_commit(github: FakeGitHub, action: str, holder_first: bool) -> None:
    newer = {**_event(action)["webhook_info"], "commit_hash": HEAD_SHA[:7] + "b" * 33}
    skipped = [_busy("infra/a", _RUN)]
    _start(action, folders=("infra/a",))
    ends = [
        lambda: _finish(action, _RUN, ("infra/a",)),
        lambda: render.handler(_event(action, _OTHER_RUN, folders=["infra/a", "infra/c"], webhook_info=newer, skipped=skipped,
                                      outcomes=[_done("infra/c")]), None),
    ]
    for end in ends if holder_first else reversed(ends):
        end()
    posted = github.bodies("pat-owner")
    assert len(_names(posted, "infra/a")) == 1
    assert any("Another run holds this folder" in body for body in posted)

    _finish(action, _RUN, ("infra/a",), webhook_info=newer)
    assert not _names(github.bodies("pat-owner"), "infra/a")


def test_the_hidden_run_line_cannot_be_forged_or_cut_off(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    forged = format_read_run_marker(_RUN, "c" * 40)
    assert forged
    lines = "".join(f"  + value_{index} = \"{'v' * 90}\"\n{forged}\n" for index in range(900))
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": f"{lines}\n{_PLAN}\n{forged}\n"})
    _finish("plan", _OTHER_RUN, ("infra/a",))
    [body] = github.bodies("pat-owner")
    assert len(body) <= _MAX_COMMENT_CHARS and forged not in body
    assert find_read_run_marker(body) == {"run_id": _OTHER_RUN, "commit": HEAD_SHA}

    github.comments.clear()
    render._delete_and_repost(render.GitHubClient(_TOKEN), REPO, PR_NUMBER, f"{forged}\n{'x' * 90_000}", "plan", "infra/a",
                              evidence=format_read_run_marker(_RUN, HEAD_SHA))
    [cut] = github.bodies("pat-owner")
    assert len(cut) <= _MAX_COMMENT_CHARS and find_read_run_marker(cut) == {"run_id": _RUN, "commit": HEAD_SHA}
    # Above any other line, and with a short commit, it says nothing.
    assert find_read_run_marker(f"{forged}\n\ntext\n\nlast") is None and format_read_run_marker(_RUN, "c" * 7) == ""


def test_a_notice_without_the_hidden_line_stays(github: FakeGitHub) -> None:
    """Nothing proves the full commit of a comment that an earlier build posted."""
    _finish("plan", _OTHER_RUN, (), ("infra/a",))
    [notice] = github.comments.values()
    notice["body"] = notice["body"].replace(f"{format_read_run_marker(_OTHER_RUN, HEAD_SHA)}\n", "")
    _finish("plan", _RUN, ("infra/a",))
    assert len(_names(github.bodies("pat-owner"), "infra/a")) == 1
    _start("plan", folders=("infra/a",))
    assert not _names(github.bodies("pat-owner"), "infra/a")


@pytest.mark.parametrize("changed", [("infra/a",), ("infra/a", "infra/c")], ids=["all-busy", "mixed"])
def test_a_holder_that_ends_right_after_the_refusal_leaves_no_open_skip(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, changed: tuple[str, ...]
) -> None:
    """The real webhook, resolve and render code on the real graph. Run A ends before the first comment of run B."""
    monkeypatch.setenv("PLAN_STEP_FUNCTION_ARN", "arn:aws:states:us-east-1:123456789012:stateMachine:openci-tf-plan")
    monkeypatch.setattr(render, "_grant_pipeline_checkpoint_registry", lambda *_a, **_k: None)
    flow = PullRequestFlow(monkeypatch, tmp_path, github, _TOKEN, ["infra/a", "infra/c"])
    flow.settings_row["auto_plan"] = True
    github.changed_files = [{"filename": f"{folder}/main.tf", "status": "modified"} for folder in changed]
    flow.read_run.changed_files = github.changed_files
    flow.read_run.locks = {"infra/a": f"{_RUN}.0123456789ab.0"}
    first_comment = render._render_placeholder
    refused: list[list[dict[str, Any]]] = []

    def after_the_holder(event: dict[str, Any]) -> dict[str, Any]:
        refused.append(event["skipped"])
        # The rows of run A are its own, and it has none of run B.
        rows, flow.read_run.rows = flow.read_run.rows, {}
        _finish("plan", _RUN, ("infra/a",))
        flow.read_run.rows = rows
        flow.read_run.run["status"] = "running"
        return first_comment(event)

    monkeypatch.setattr(render, "_render_placeholder", after_the_holder)
    flow.pull_request("opened")
    flow.run_execution(render_read_outer_definition())

    assert [item["holder_run_id"] for item in refused[0]] == [_RUN]
    posted = github.bodies("pat-owner")
    assert not _names(posted, "infra/a") and not any("Another run holds this folder" in body for body in posted)
    assert len(_folder_results(posted, "infra/a")) == 1
    assert len(posted) >= 1


def test_an_older_result_or_an_unfinished_one_does_not_answer_the_skip(github: FakeGitHub) -> None:
    _finish("plan", _RUN, ("infra/a",))
    asked = _command(_OTHER_RUN, github.add_comment("alice", "tf plan infra/a,infra/c"))
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a",), **asked)
    assert len(_names(github.bodies("pat-owner"), "infra/a")) == 1

    asked = _command(_OTHER_RUN, github.add_comment("alice", "tf plan infra/b,infra/c"))
    _start("plan", folders=("infra/b",))
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/b",), **asked)
    assert len(_names(github.bodies("pat-owner"), "infra/b")) == 1


def test_a_person_cannot_answer_a_skip(github: FakeGitHub) -> None:
    _start_partly("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    marker = f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::plan:infra/a -->"
    github.add_comment("mallory", f"### Plan for `infra/a`: 1 to add\n\n**Commit:** `aaaaaaa`\n\n{marker}")
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    assert len(_names(github.bodies("pat-owner"), "infra/a")) == 1


def test_each_result_answers_its_own_folder_of_a_skip(github: FakeGitHub) -> None:
    """One holder ends before the run that skipped three folders, and two end after it."""
    _start_partly("plan", _OTHER_RUN, ("infra/c",), ("infra/a", "infra/b", "infra/d"))
    _finish("plan", _RUN, ("infra/a",))
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a", "infra/b", "infra/d"))

    def listed() -> str:
        bodies = _skip_lists(github.bodies("pat-owner"))
        assert bodies
        return bodies[0]

    table = listed()
    assert "skipped" in table.split("\n", 1)[0]
    assert any("infra/a" in line and "✅" in line for line in table.splitlines())
    _finish("plan", _RUN, ("infra/b",))
    table = listed()
    assert any("infra/b" in line and "✅" in line for line in table.splitlines())
    assert len(_names(github.bodies("pat-owner"), "infra/d")) == 1
    _finish("plan", _RUN, ("infra/d",))
    [summary] = _skip_lists(github.bodies("pat-owner"))
    assert "`infra/c`" in summary
    assert not any("⏭️ blocked" in line for line in summary.splitlines() if line.startswith("|"))


def test_an_answered_skip_keeps_the_other_advice_of_the_list(github: FakeGitHub) -> None:
    drifted = {**_done("infra/c"), "drift_detected": True}
    failed = {**_done("infra/d"), "status": "failed", "succeeded": False, "error": "sample error"}
    render.handler(_event("drift", _OTHER_RUN, folders=["infra/c", "infra/d", "infra/a"], outcomes=[drifted, failed],
                          skipped=[_busy("infra/a")]), None)
    [before] = _skip_lists(github.bodies("pat-owner"), action="drift")
    assert "⏭️ blocked" in before and "`infra/d`" in before

    _finish("drift", _RUN, ("infra/a",))
    [after] = _skip_lists(github.bodies("pat-owner"), action="drift")
    assert "`infra/d`" in after
    assert before.count("⏭️ blocked") > after.count("⏭️ blocked")
    assert not _names(github.bodies("pat-owner"), "infra/a")


@pytest.mark.usefixtures("progress_registry")
def test_a_pipeline_preview_answers_the_skip_of_its_folders(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", lambda **_: None)
    _start_partly("plan", _RUN, ("infra/x",), ("infra/a", "infra/z"))
    _preview(github)
    _finish("plan", _RUN, ("infra/x",), ("infra/a", "infra/z"))
    posted = github.bodies("pat-owner")
    assert not _names(posted, "infra/a") and len(_names(posted, "infra/z")) == 1


@pytest.mark.usefixtures("progress_registry")
def test_an_earlier_pipeline_preview_answers_the_skip_only_when_it_held_the_folder(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", lambda **_: None)
    _preview(github)
    skipped = [_busy("infra/a", _OTHER_RUN), _busy("infra/b", "1787000000002.abc12347"), _busy("infra/z", _OTHER_RUN)]
    fields = {"folders": ["infra/a", "infra/b", "infra/z"], "skipped": skipped}
    render.handler(_event("plan", placeholder=True, map_items=[], **fields), None)
    render.handler(_event("plan", outcomes=[], **fields), None)
    posted = github.bodies("pat-owner")
    assert [len(_names(posted, folder)) for folder in ("infra/a", "infra/b", "infra/z")] == [0, 1, 1]


def test_a_list_that_goes_away_during_the_edit_does_not_stop_the_result(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    edit = render.GitHubClient.update_comment

    def update(client: Any, repo: str, comment_id: int, body: str) -> Any:
        if "another run posted its result" in body:
            github.comments.pop(comment_id, None)
        return edit(client, repo, comment_id, body)

    monkeypatch.setattr(render.GitHubClient, "update_comment", update)
    _finish("plan", _RUN, ("infra/a",))
    assert _folder_results(github.bodies("pat-owner"), "infra/a")


def test_a_late_skip_never_changes_the_status_of_the_folder(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(render, "get_commit_status_token", lambda _path: _TOKEN)
    _start_partly("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    _finish("plan", _RUN, ("infra/a",))

    def of_folder() -> list[dict[str, Any]]:
        return [status for status in github.statuses if status["context"].endswith(": infra/a")]

    before = of_folder()
    assert len(before) == 1
    _finish("plan", _OTHER_RUN, ("infra/c",), ("infra/a",))
    assert of_folder() == before


def test_a_result_keeps_the_reason_why_nothing_was_planned(github: FakeGitHub) -> None:
    render.handler(_event("plan", _OTHER_RUN, outcomes=[], skipped=[], no_op_reason="a folder was removed"), None)
    _finish("plan", _RUN, ("infra/a",))
    assert any("a folder was removed" in body for body in github.bodies("pat-owner"))


def test_the_next_run_that_starts_the_folder_removes_its_skip_notice(github: FakeGitHub) -> None:
    _finish("plan", _RUN, (), ("infra/a", "infra/b"))
    assert len(github.bodies("pat-owner")) == 3
    _start("plan", _OTHER_RUN, folders=("infra/a",))

    bodies = github.bodies("pat-owner")
    assert not _skip_notices(bodies, "infra/a")
    assert _skip_notices(bodies, "infra/b")


@pytest.mark.parametrize("started", [(), ("infra/c",)])
@pytest.mark.parametrize("action", ["plan", "report"])
def test_a_busy_run_that_stops_removes_only_its_own_progress(
    github: FakeGitHub, action: str, started: tuple[str, ...]
) -> None:
    _start(action)
    progress = github.bodies("pat-owner")
    _start_partly(action, _OTHER_RUN, started, ("infra/a",))
    assert len(github.bodies("pat-owner")) == 4 + len(started)
    _stop(action, run_id=_OTHER_RUN)

    bodies = github.bodies("pat-owner")
    assert bodies[:3] == progress and len(bodies) == 4
    assert "openci-tf run failed at RunFolders" in bodies[3]


def test_an_automatic_plan_without_folders_keeps_the_running_plan(github: FakeGitHub) -> None:
    _start("plan")
    progress = github.bodies("pat-owner")
    for _ in range(2):
        render.handler(_event("plan", _OTHER_RUN, folders=[], no_op_reason="no configured folders are affected"), None)

    bodies = github.bodies("pat-owner")
    assert bodies[:3] == progress and len(bodies) == 4
    assert bodies[3].startswith("## Plan skipped\n")


def test_a_refused_pipeline_plan_keeps_the_running_plan(github: FakeGitHub) -> None:
    _start("plan")
    progress = github.bodies("pat-owner")
    outcome = {"folder": "config", "status": "infrastructure_error", "error": "folder 'infra/a' is locked"}
    render.handler(_event("plan", _OTHER_RUN, outcomes=[outcome], skipped=[]), None)

    bodies = github.bodies("pat-owner")
    assert bodies[:3] == progress and "is locked" in bodies[3]


@pytest.fixture
def progress_registry(github: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, [])
    monkeypatch.setattr(render.UnmergedApplyLookup, "for_run_folder", lambda *_: None)


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The stored results of the pipeline. Like the table, it returns what was saved."""
    state: dict[str, Any] = {}
    monkeypatch.setattr(pipeline_aggregate, "get_pipeline_aggregate_state", lambda **_: state or None)
    monkeypatch.setattr(pipeline_aggregate, "save_pipeline_aggregate_state", lambda **fields: state.update(fields))
    monkeypatch.setattr(render, "_source_plan_run_id", lambda *_: None)
    return state


def _step_event(action: str, run_id: str, step: int, folder: str, **fields: Any) -> dict[str, Any]:
    """Only the fields that the mutation state machines pass on."""
    event = _event(action, run_id, folders=[folder], requested_comment_body=f"tf {action} pipeline core step {step}", **fields)
    event["webhook_info"] |= {
        "trigger_id": "sample-trigger", "pipeline": "core", "pipeline_sha256": _PIPELINE_SHA,
        "pipeline_step_index": step, "pipeline_step_count": 3, "comment_body": f"tf {action} confirm deadbeef",
    }
    return event


def _apply_step(step: int, folder: str, action: str = "apply") -> None:
    render.handler(_step_event(action, f"178600000000{step}.abc12345", step, folder, outcomes=[_done(folder)], skipped=[]), None)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("redo", [False, True])
def test_a_config_stop_on_a_pipeline_step_changes_no_step_result(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], action: str, redo: bool
) -> None:
    reason = "folder 'infra/b' is locked during pipeline resolution"
    _registry(monkeypatch, [], {"failure": {"stage": "resolve", "summary": reason}})
    _apply_step(1, "infra/a", action)
    if redo:
        _apply_step(2, "infra/b", action)
    before, listed = copy.deepcopy(saved), github.bodies("pat-owner")
    outcome = {"folder": "config", "status": "infrastructure_error", "error": "configuration resolution failed"}
    result = render.handler(_step_event(action, _OTHER_RUN, 2, "infra/b", outcomes=[outcome], skipped=[]), None)

    assert result["execution_failed"] is True
    assert saved == before
    bodies = github.bodies("pat-owner")
    # Each finished step keeps its own comment, and the stopped step gets one more.
    assert len(listed) == (2 if redo else 1)
    assert bodies[:-1] == listed
    bodies = [*listed[-1:], bodies[-1]]
    assert bodies[1].startswith(f"## {action.title()} not started ❌: pipeline `core` step 2\n")
    assert reason in bodies[1] and "this run changed nothing" in bodies[1]
    assert f"`tf {action} pipeline core step 2`" in bodies[1]
    assert "Confirmed ✅" not in bodies[1] and "`config`" not in bodies[1] and "deadbeef" not in bodies[1]


def test_a_config_stop_does_not_need_the_recorded_reason(github: FakeGitHub, saved: dict[str, Any]) -> None:
    outcome = {"folder": "config", "status": "infrastructure_error", "error": "configuration resolution failed"}
    render.handler(_step_event("apply", _RUN, 1, "infra/a", outcomes=[outcome], skipped=[]), None)

    [body] = github.bodies("pat-owner")
    assert "configuration resolution failed" in body and not saved


def test_a_real_folder_named_config_is_a_normal_step(github: FakeGitHub, saved: dict[str, Any]) -> None:
    _apply_step(1, "config")
    [body] = github.bodies("pat-owner")
    assert "- Step 1/3 · `config`: Apply succeeded ✅" in body


@pytest.mark.parametrize("failed_step", [2, 3])
def test_a_stopped_step_is_not_hidden_by_earlier_confirmed_results(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], failed_step: int
) -> None:
    """Step 2 stops for the first time, or step 3 stops when it is repeated after a finished pipeline."""
    folders = {1: "infra/a", 2: "infra/b", 3: "infra/c"}
    _rows_by_run(monkeypatch, {_OTHER_RUN: [_failed_row(folders[failed_step])]})
    for step in (1,) if failed_step == 2 else (1, 2, 3):
        _apply_step(step, folders[step])
    before, finished = copy.deepcopy(saved), github.bodies("pat-owner")
    render.handler(_step_event("apply", _OTHER_RUN, failed_step, folders[failed_step],
                               pipeline_failure={"failed_step": "RunFoldersSequential"}), None)

    bodies = github.bodies("pat-owner")
    assert bodies[:-1] == finished and saved == before
    bodies = [listed := finished[-1], bodies[-1]]
    assert "0 failed" not in listed and "complete" not in listed
    assert f"**{1 if failed_step == 2 else 3} confirmed succeeded**" in listed
    assert "A run that stopped has its own comment and is not counted here." in listed
    assert bodies[1].startswith(f"## Apply failed ❌: pipeline `core` step {failed_step}\n")
    assert "This run is not counted in the results of other steps" in bodies[1]


def _preview(github: FakeGitHub, action: str = "plan") -> str:
    steps = [["infra/b", "infra/c"], ["infra/a"]] if action == "plan_destroy" else [["infra/a"], ["infra/b", "infra/c"]]
    folders = [folder for step in steps for folder in step]
    event = _event(action, _OTHER_RUN, folders=folders, steps=steps, pipeline_plan_focus=True,
                   outcomes=[_done(folder) for folder in folders], skipped=[])
    event["webhook_info"] |= {"trigger_id": "sample-trigger", "pipeline": "core"}
    render.handler(event, None)
    return github.bodies("pat-owner")[-1]


@pytest.mark.usefixtures("progress_registry")
@pytest.mark.parametrize(
    ("action", "folders"),
    [("plan", ("infra/a", "infra/b", "infra/c")), ("plan_destroy", ("infra/c", "infra/b", "infra/a"))],
)
@pytest.mark.parametrize("completed", [0, 1, 2, 3])
def test_preview_reflects_recorded_progress_without_operational_advice(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, action: str, folders: tuple[str, ...], completed: int
) -> None:
    verb = "destroy" if action == "plan_destroy" else "apply"
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN, "destroy.plan.out": _PLAN})
    identities: list[dict[str, Any]] = []

    def checkpoint(**identity: Any) -> dict[str, Any] | None:
        identities.append(identity)
        step = identity["step_index"]
        return {"pipeline_checkpoint_completed_at": 100 + step} if step <= completed else None

    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", checkpoint)
    body = _preview(github, action)

    # The same identity as the gate that checks the next request.
    assert {identity["pipeline_sha256"] for identity in identities} == {_PIPELINE_SHA}
    assert {identity["action"] for identity in identities} == {verb}
    queried = [identity["step_index"] for identity in identities]
    if completed == 0:
        assert queried == [1]
    elif completed < 3:
        assert queried == list(range(1, completed + 2))
    else:
        assert queried == [1, 2, 3]
    _assert_preview_has_no_operational_advice(body)
    assert "| 1/2 |" in body
    assert f"`{folders[0]}`" in body
    step_layout = (
        [["infra/a"], ["infra/b", "infra/c"]]
        if action == "plan"
        else [["infra/b", "infra/c"], ["infra/a"]]
    )
    for step_index, group in enumerate(step_layout, start=1):
        assert f"| {step_index}/2 |" in body
        for folder in group:
            assert f"`{folder}`" in body

@pytest.mark.usefixtures("progress_registry")
def test_preview_continues_after_the_step_that_was_repeated_last(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    completed = {1: 300, 2: 200}
    monkeypatch.setattr(
        run_registry, "find_latest_successful_pipeline_checkpoint",
        lambda **identity: {"pipeline_checkpoint_completed_at": completed[identity["step_index"]]}
        if identity["step_index"] in completed else None,
    )
    body = _preview(github)
    _assert_preview_has_no_operational_advice(body)
    assert "| 2/2 | `infra/b` |" in body


@pytest.mark.usefixtures("progress_registry")
@pytest.mark.parametrize(
    "error",
    [EndpointConnectionError(endpoint_url="https://registry.example.test"), run_registry.RunRegistryError("bad row")],
)
def test_preview_does_not_invent_progress_that_it_cannot_read(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:

    def unreadable(**_: Any) -> None:
        raise error

    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", unreadable)
    body = _preview(github)
    _assert_preview_has_no_operational_advice(body)
    assert "| 1/2 |" in body and "confirmed success" not in body.lower()


@pytest.mark.usefixtures("progress_registry")
@pytest.mark.parametrize(("action", "preview"), [("apply", "plan"), ("destroy", "plan_destroy")])
def test_a_replan_after_a_stopped_repeat_agrees_with_the_failure_comment(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], action: str, preview: str
) -> None:
    """All steps succeed, a repeat of the last one stops, then the whole pipeline is planned again."""
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN, "destroy.plan.out": _PLAN})
    monkeypatch.setattr(
        run_registry, "find_latest_successful_pipeline_checkpoint",
        lambda **identity: {"pipeline_checkpoint_completed_at": 100 + identity["step_index"]},
    )
    for step, folder in enumerate(("infra/a", "infra/b", "infra/c"), start=1):
        _apply_step(step, folder, action)
    monkeypatch.setattr(run_registry, "list_folder_records", lambda _run: [_failed_row("infra/c")])
    render.handler(_step_event(action, _OTHER_RUN, 3, "infra/c",
                               pipeline_failure={"failed_step": "RunFoldersSequential"}), None)
    *listed, failure = github.bodies("pat-owner")
    assert len(listed) == 3
    _start(preview, _OTHER_RUN, pipeline_plan_focus=True)
    body = _preview(github, preview)

    assert github.bodies("pat-owner") == [*listed, failure, body]
    assert f"`tf {action} pipeline core step 3`" in failure
    _assert_preview_has_no_operational_advice(body)


@pytest.mark.usefixtures("progress_registry")
def test_a_destroy_preview_keeps_the_pipeline_result_and_replaces_an_older_preview(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any]
) -> None:
    """The replan that each later step needs must not delete what the earlier steps recorded."""
    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", lambda **_: None)
    _apply_step(1, "infra/a", "destroy")
    [listed] = github.bodies("pat-owner")
    for _ in range(2):
        _start("plan_destroy", _OTHER_RUN, pipeline_plan_focus=True)
        preview = _preview(github, "plan_destroy")
        assert github.bodies("pat-owner") == [listed, preview]
    _finish("plan_destroy", _OTHER_RUN, ("infra/z",))
    assert listed in github.bodies("pat-owner")

    _apply_step(2, "infra/b", "destroy")
    results = [body for body in github.bodies("pat-owner") if body.startswith("## Pipeline destroy `core`")]
    # The new step has every result so far, the earlier step keeps its comment, and the used preview goes.
    assert len(results) == 2 and results[0] == listed and "**2 confirmed succeeded**" in results[1]
    assert preview not in github.bodies("pat-owner")


# A configuration that did not resolve is reported as "config", which can also be a real folder

_CONFIG_ERROR = "openci-tf configuration error"
_READ_ACTIONS = ["plan", "plan_destroy", "drift", "report"]


def _config_stop(action: str, reason: str = "sample reason") -> None:
    outcome = {"folder": "config", "status": "infrastructure_error", "error": reason}
    render.handler(_event(action, _OTHER_RUN, outcomes=[outcome], skipped=[]), None)


@pytest.mark.parametrize("action", _READ_ACTIONS)
def test_a_folder_named_config_and_a_config_stop_keep_their_own_comments(github: FakeGitHub, action: str) -> None:
    _finish(action, _RUN, ("config",))
    result = github.bodies("pat-owner")
    _config_stop(action, "first reason")
    _config_stop(action, "second reason")

    bodies = github.bodies("pat-owner")
    # The result stays, and the second stop replaces only the first.
    assert bodies[:-1] == result
    assert _CONFIG_ERROR in bodies[-1] and "second reason" in bodies[-1]

    _finish(action, _RUN, ("config",))
    after = github.bodies("pat-owner")
    assert bodies[-1] in after
    # A list links to its folder comments, which have new ids.
    plain = [sorted(re.sub(r"issuecomment-\d+", "", body) for body in found) for found in (after, bodies)]
    assert plain[0] == plain[1]


@pytest.mark.parametrize("action", [*_READ_ACTIONS, "apply", "destroy"])
def test_a_config_stop_keeps_the_progress_of_a_folder_named_config(github: FakeGitHub, action: str) -> None:
    _start(action, folders=("config",))
    progress = github.bodies("pat-owner")
    # A single-folder report posts one progress comment; multi-folder read actions also post a shared list.
    assert len(progress) == (1 if action in {"apply", "destroy", "report"} else 2)
    _config_stop(action)

    bodies = github.bodies("pat-owner")
    assert bodies[:-1] == progress and "sample reason" in bodies[-1]

    _finish(action, _RUN, ("config",))
    bodies = github.bodies("pat-owner")
    assert not any(body in bodies for body in progress[:1])
    assert any("sample reason" in body for body in bodies)


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_mutation_config_stop_keeps_the_result_and_the_destroy_plan_of_a_folder_named_config(
    github: FakeGitHub, action: str
) -> None:
    _finish(action, _RUN, ("config",))
    _finish("plan_destroy", _RUN, ("config",))
    before = github.bodies("pat-owner")
    assert len(before) == 2
    _config_stop(action)

    bodies = github.bodies("pat-owner")
    assert bodies[:2] == before and len(bodies) == 3
