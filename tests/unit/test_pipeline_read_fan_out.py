# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A pipeline read starts every folder in one Map. Check what each exit leaves behind."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.read_outer_walk import RUN_ID, ReadRun


def _path_ends(path: list[str], suffix: list[str]) -> bool:
    return len(path) >= len(suffix) and path[-len(suffix) :] == suffix


def _deferred_publication_text(run: ReadRun) -> str:
    pending = run._publication_pending.get(RUN_ID)
    if not pending:
        return ""
    raw = run._bundle_bytes.get(str(pending["bundle_s3_uri"]), b"")
    return raw.decode("utf-8")

_FOLDERS = ["infra/vpc", "infra/rds", "infra/ec2", "infra/app"]
_PIPELINE = """steps:
  - folder: infra/vpc
  - parallel:
      - folder: infra/rds
      - folder: infra/ec2
  - folder: infra/app
"""
_STEPS = {"infra/vpc": 1, "infra/rds": 2, "infra/ec2": 2, "infra/app": 3}


@pytest.fixture(scope="module")
def definition() -> dict[str, Any]:
    return render_read_outer_definition()


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ReadRun:
    pipeline = tmp_path / ".openci_tf" / "pipelines" / "core.yaml"
    pipeline.parent.mkdir(parents=True)
    pipeline.write_text(_PIPELINE, encoding="utf-8")
    return ReadRun(monkeypatch, tmp_path, _FOLDERS)


def _rows(run: ReadRun, field: str) -> dict[str, Any]:
    return {folder: row[field] for folder, row in run.rows.items()}


@pytest.mark.parametrize(
    ("action", "order", "steps"),
    [
        ("plan", _FOLDERS, _STEPS),
        ("drift", _FOLDERS, _STEPS),
        (
            "plan_destroy",
            ["infra/app", "infra/rds", "infra/ec2", "infra/vpc"],
            {"infra/app": 1, "infra/rds": 2, "infra/ec2": 2, "infra/vpc": 3},
        ),
    ],
)
def test_every_folder_starts_in_one_map_and_keeps_its_step(
    definition: dict[str, Any], run: ReadRun, action: str, order: list[str], steps: dict[str, int]
) -> None:
    assert run.start(definition, action=action, pipeline="core") == "Done"

    [items] = run.maps
    assert [item["folder"] for item in items] == order
    assert {item["folder"]: item["step_index"] + 1 for item in items} == steps
    assert len({item["execution_id"] for item in items}) == len(order)
    assert _rows(run, "step_index") == steps
    assert set(_rows(run, "status").values()) == {"succeeded"}
    assert run.run["status"] == "succeeded"
    assert run.run["step_count"] == 3
    assert run.locks == {}
    body = run.comments["all"]
    positions = [body.index(folder) for folder in order]
    assert positions == sorted(positions)


@pytest.mark.parametrize("failure", ["failed_plans", "failed_starts"])
@pytest.mark.parametrize("target", ["github_pr", "registry"])
def test_one_failed_folder_leaves_the_others_their_own_result(
    definition: dict[str, Any], run: ReadRun, failure: str, target: str
) -> None:
    getattr(run, failure).add("infra/rds")

    last = run.start(
        definition,
        action="plan",
        pipeline="core",
        notification_target={"type": target, "pr_number": 1},
    )

    assert last == "PipelineFailed"
    assert [item["folder"] for item in run.maps[0]] == _FOLDERS
    assert run.run["status"] == "failed"
    failed = "failed" if failure == "failed_plans" else "infrastructure_error"
    assert _rows(run, "status") == {folder: "succeeded" for folder in _FOLDERS} | {"infra/rds": failed}
    assert _rows(run, "step_index") == _STEPS
    assert run.locks == {}
    if target == "registry":
        assert run.comments == {}
        return
    archive = _deferred_publication_text(run)
    assert archive
    for folder in ("infra/vpc", "infra/ec2", "infra/app"):
        assert f"# plan of {folder}" in archive
    assert "infra/rds" in archive and "failed" in archive
    assert "not run" not in archive.lower()


def test_failed_drift_folder_does_not_hide_the_others(definition: dict[str, Any], run: ReadRun) -> None:
    run.failed_plans.add("infra/vpc")
    run.drifted.add("infra/app")

    assert run.start(definition, action="drift", pipeline="core") == "PipelineFailed"

    assert run.run["status"] == "failed"
    assert run.run["drift_detected"] is True
    assert set(run.rows) == set(_FOLDERS)
    assert run.locks == {}
    archive = _deferred_publication_text(run)
    assert "infra/vpc" in archive and "failed" in archive
    assert "infra/rds" in archive and "infra/ec2" in archive
    assert "infra/app" in archive
    assert "not run" not in archive.lower()


def test_map_failure_keeps_finished_rows_and_fails_the_missing_ones(
    definition: dict[str, Any], run: ReadRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = run._child

    def second_folder_breaks_the_map(item: dict[str, Any]) -> dict[str, Any]:
        if item["folder"] == "infra/rds":
            run.broken_states.add("NormalizeFolderOutcome")
        return child(item)

    monkeypatch.setattr(run, "_child", second_folder_breaks_the_map)

    assert run.start(definition, action="plan", pipeline="core") == "PipelineFailed"

    assert _path_ends(
        run.path,
        [
            "RunFolders",
            "FailRunFolders",
            "RenderPipelineFailure",
            "RouteAfterRender",
            "StartGithubDelivery",
            "DeliverGithubPR",
            "RouteAfterGithubDelivery",
            "FinalizeRun",
            "PipelineFailed",
        ],
    )
    assert "failed at RunFolders" in run.comments["pipeline-failure"]
    assert run.run["status"] == "failed"
    assert _rows(run, "status") == {
        "infra/vpc": "succeeded", "infra/rds": "succeeded", "infra/ec2": "failed", "infra/app": "failed",
    }
    assert _rows(run, "step_index") == _STEPS
    assert run.locks == {}


def test_map_failure_is_finalized_when_its_comment_fails_too(
    definition: dict[str, Any], run: ReadRun
) -> None:
    run.broken_states |= {"NormalizeFolderOutcome", "RenderPipelineFailure"}

    assert run.start(definition, action="plan", pipeline="core") == "PipelineFailed"

    assert run.path[-3:] == ["RenderPipelineFailure", "FinalizeRun", "PipelineFailed"]
    assert run.run["status"] == "failed"
    assert _rows(run, "status") == {
        "infra/vpc": "succeeded", "infra/rds": "failed", "infra/ec2": "failed", "infra/app": "failed",
    }
    assert _rows(run, "step_index") == _STEPS
    assert run.locks == {}


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_render_failure_keeps_the_rows_and_releases_the_locks(
    definition: dict[str, Any], run: ReadRun, cleanup_fails: bool
) -> None:
    run.broken_comments = True
    if cleanup_fails:
        run.broken_states.add("FinalizeAfterRenderFailure")
        run.broken_states.add("RenderPR")
    last = run.start(definition, action="plan", pipeline="core")

    assert _rows(run, "status") == {folder: "succeeded" for folder in _FOLDERS}
    if cleanup_fails:
        assert last == "FinalizeRunFailed"
        assert run.run["status"] == "running"
        assert run.locks
    else:
        assert last == "Done"
        assert run.run["status"] == "succeeded"
        assert run.locks == {}


@pytest.mark.parametrize("placeholder_fails", [False, True])
def test_no_affected_folder_ends_in_the_render_without_a_map(
    definition: dict[str, Any], run: ReadRun, placeholder_fails: bool
) -> None:
    run.changed_files = [{"filename": "README.md", "status": "modified"}]
    if placeholder_fails:
        run.broken_states.add("RenderPlaceholder")

    assert run.start(definition, action="plan", affected_flag=True) == "Done"

    assert _path_ends(
        run.path,
        [
            "RenderPlaceholder",
            "NextStep",
            "RenderPR",
            "RouteAfterRender",
            "StartGithubDelivery",
            "DeliverGithubPR",
            "RouteAfterGithubDelivery",
            "Done",
        ],
    )
    assert run.maps == []
    assert run.rows == {}
    assert run.run["status"] == "succeeded"
    assert "## Plan skipped" in run.comments["./skipped"]
    assert "all" not in run.comments


@pytest.mark.parametrize("placeholder_fails", [False, True])
def test_locked_folders_end_in_the_render_without_a_map(
    definition: dict[str, Any], run: ReadRun, placeholder_fails: bool
) -> None:
    run.locks = {"infra/vpc": "other", "infra/rds": "other"}
    if placeholder_fails:
        run.broken_states.add("RenderPlaceholder")

    last = run.start(definition, action="plan", folders=["infra/vpc", "infra/rds"])

    assert last == "PipelineFailed"
    assert _path_ends(
        run.path,
        [
            "RenderPlaceholder",
            "NextStep",
            "RenderPR",
            "RouteAfterRender",
            "StartGithubDelivery",
            "DeliverGithubPR",
            "RouteAfterGithubDelivery",
            "FinalizeRun",
            "PipelineFailed",
        ],
    )
    assert run.maps == []
    assert run.run["status"] == "skipped"
    assert _rows(run, "status") == {"infra/vpc": "in_progress", "infra/rds": "in_progress"}
    archive = _deferred_publication_text(run)
    assert "in use" in archive or "in progress" in archive
    assert not {"infra/vpc", "infra/rds", "all"} & set(run.comments)
    assert run.locks == {"infra/vpc": "other", "infra/rds": "other"}


def test_a_list_with_one_locked_folder_plans_the_others(definition: dict[str, Any], run: ReadRun) -> None:
    run.locks = {"infra/vpc": "other"}

    assert run.start(definition, action="plan", folders=["infra/vpc", "infra/rds"]) == "PipelineFailed"

    assert [[item["folder"] for item in items] for items in run.maps] == [["infra/rds"]]
    assert _rows(run, "status") == {"infra/rds": "succeeded", "infra/vpc": "in_progress"}
    assert run.run["status"] == "skipped"
    assert run.locks == {"infra/vpc": "other"}


def test_one_locked_folder_refuses_the_whole_pipeline(definition: dict[str, Any], run: ReadRun) -> None:
    run.locks = {"infra/app": "other"}

    assert run.start(definition, action="plan", pipeline="core") == "PipelineFailed"

    assert run.path == [
        "ValidateAndResolve",
        "NormalizeConfigError",
        "RenderPR",
        "RouteAfterRender",
        "StartGithubDelivery",
        "DeliverGithubPR",
        "RouteAfterGithubDelivery",
        "FinalizeRun",
        "PipelineFailed",
    ]
    assert run.maps == []
    assert run.run["status"] == "failed"
    assert _rows(run, "status") == {"config": "infrastructure_error"}
    assert run.rows["config"]["execution_id"] == f"config-{RUN_ID}"
    assert run.locks == {"infra/app": "other"}
    # The state machine keeps only the step name. The reason is on the run.
    assert run.run["failure"] == {
        "stage": "resolve", "summary": "another run holds folder 'infra/app', so nothing was started",
    }
    archive = _deferred_publication_text(run) or "\n".join(run.comments.values())
    assert "in use" in archive and "infra/app" in archive


def test_map_pipeline_failure_defers_github_until_delivery(
    definition: dict[str, Any], run: ReadRun, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = run._child

    def second_folder_breaks_the_map(item: dict[str, Any]) -> dict[str, Any]:
        if item["folder"] == "infra/rds":
            run.broken_states.add("NormalizeFolderOutcome")
        return child(item)

    monkeypatch.setattr(run, "_child", second_folder_breaks_the_map)
    posted_before_delivery: list[str] = []
    original_comment = run._comment

    def track_posts(*args: Any, **kwargs: Any) -> int:
        if "DeliverGithubPR" not in run.path:
            posted_before_delivery.append(kwargs.get("action") or kwargs.get("folder") or "")
        return original_comment(*args, **kwargs)

    run._comment = track_posts  # type: ignore[method-assign]

    assert run.start(definition, action="plan", pipeline="core") == "PipelineFailed"

    assert posted_before_delivery == []
    assert "failed at RunFolders" in run.comments["pipeline-failure"]
