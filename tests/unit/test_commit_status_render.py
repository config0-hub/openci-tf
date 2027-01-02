# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A plan command ends with one commit status per folder, through the real webhook and render code."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.domain.formatters.commit_status import stopped_commit_status
from src.platform.aws import run_registry
from src.services.render import handler as render
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHubApp
from tests.helpers.pull_request_flow import TOKEN_PATH, PullRequestFlow
from tests.helpers.read_outer_walk import RUN_ID

FOLDERS = ["infra/a", "infra/b", "infra/busy"]


def _deliver_pending_github(flow: PullRequestFlow) -> None:
    """Finish deferred github publication the outer walk stored but did not deliver."""
    if RUN_ID not in flow.read_run._publication_pending:
        return
    render.handler(
        {
            "publish_pending_github_pr": True,
            "run_id": RUN_ID,
            "webhook_info": {
                "repo_name": REPO,
                "pr_number": PR_NUMBER,
                "commit_hash": HEAD_SHA,
            },
            "settings": {"ssm_openci_tf_github_token": TOKEN_PATH},
        },
        None,
    )


def _run_to_delivery(flow: PullRequestFlow, definition: dict[str, Any]) -> str:
    ending = flow.run_execution(definition)
    _deliver_pending_github(flow)
    return ending

_READ_STATE_MACHINE = "arn:aws:states:us-east-1:123456789012:stateMachine:openci-tf-plan"


@pytest.fixture(autouse=True)
def _per_operation_state_machine_arns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Webhook start-run reads lane-specific ARNs, not only the legacy alias."""
    for name in (
        "STEP_FUNCTION_ARN",
        "PLAN_STEP_FUNCTION_ARN",
        "PLAN_DESTROY_STEP_FUNCTION_ARN",
        "DRIFT_STEP_FUNCTION_ARN",
        "REPORT_STEP_FUNCTION_ARN",
    ):
        monkeypatch.setenv(name, _READ_STATE_MACHINE)


@pytest.fixture(scope="module")
def definition() -> dict[str, Any]:
    return render_read_outer_definition()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHubApp:
    return FakeGitHubApp(monkeypatch)


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: FakeGitHubApp) -> PullRequestFlow:
    flow = PullRequestFlow(monkeypatch, tmp_path, github, github.credential, FOLDERS)
    flow.read_run.failed_plans = {"infra/b"}
    flow.read_run.locks = {"infra/busy": "another-run"}
    monkeypatch.setattr(render, "_verified_manifest", lambda *_, **__: {"artifacts": []})
    monkeypatch.setattr(render, "_unexpired_checksums", lambda *_: {})
    return flow


def _states(github: FakeGitHubApp) -> dict[str, str]:
    return {status["context"]: status["state"] for status in github.statuses}


def _add_pipeline(flow: PullRequestFlow) -> None:
    pipeline = flow.read_run.clone / ".openci_tf" / "pipelines" / "main.yaml"
    pipeline.parent.mkdir(parents=True)
    pipeline.write_text("steps:\n  - folder: infra/a\n  - folder: infra/b\n", encoding="utf-8")


def test_each_folder_reports_on_the_planned_commit_while_it_is_locked(
    monkeypatch: pytest.MonkeyPatch, flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any]
) -> None:
    held: list[set[str]] = []
    allowed = github.may_write_statuses
    monkeypatch.setattr(
        github, "may_write_statuses", lambda token: held.append(set(flow.read_run.locks)) or allowed(token)
    )

    assert flow.comment("tf plan infra/a,infra/b,infra/busy")[0] == 200
    _run_to_delivery(flow, definition)

    assert _states(github) == {"openci-tf/plan: infra/a": "success", "openci-tf/plan: infra/b": "failure"}
    assert {status["sha"] for status in github.statuses} == {HEAD_SHA}
    posted = [comment["body"] for comment in github.comments.values()]
    for status in github.statuses:
        folder = status["context"].removeprefix("openci-tf/plan: ")
        assert any(folder in body for body in posted)
        link, _, _comment_id = status["target_url"].partition("#issuecomment-")
        assert link == f"https://github.com/{REPO}/pull/{PR_NUMBER}"
    assert ["infra/a" in held[0], "infra/b" in held[1]] == [True, True]


def test_a_credential_without_the_permission_changes_nothing_else(
    flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any]
) -> None:
    github.statuses_granted = False

    flow.comment("tf plan infra/a")

    assert _run_to_delivery(flow, definition) == "Done"
    assert github.statuses == []
    assert any("# plan of infra/a" in body for body in github.bodies(FakeGitHubApp.LOGIN))
    assert flow.read_run.run["status"] == "succeeded"
    assert flow.read_run.locks == {"infra/busy": "another-run"}


@pytest.mark.parametrize(
    ("command", "context"), [("tf plan", "openci-tf/plan"), ("tf plan --destroy", "openci-tf/destroy-plan")]
)
def test_a_pipeline_preview_reports_each_folder_without_a_comment_of_its_own(
    flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any], command: str, context: str
) -> None:
    _add_pipeline(flow)

    assert flow.comment(f"{command} pipeline main")[0] == 200
    _run_to_delivery(flow, definition)

    assert _states(github) == {f"{context}: infra/a": "success", f"{context}: infra/b": "failure"}
    # Pipeline preview is one shared comment; per-folder statuses do not link to their own issue comments.
    pipeline_previews = [
        comment
        for comment in github.comments.values()
        if comment["body"].startswith("## Pipeline ") and "openci-tf:read-run" in comment["body"]
    ]
    assert len(pipeline_previews) == 1
    assert all("#issuecomment-" not in (status.get("target_url") or "") for status in github.statuses)


@pytest.mark.parametrize("start", ["automatic", "tf plan pipeline main", "tf plan --destroy pipeline main"])
def test_a_folder_named_like_the_status_of_another_one_cannot_hide_its_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: FakeGitHubApp, definition: dict[str, Any], start: str
) -> None:
    action = "plan_destroy" if "--destroy" in start else "plan"
    failed = "infra/A"
    found = stopped_commit_status(failed, action=action)
    assert found is not None
    similar = [found.context.partition(": ")[2].lower(), "infra/a [0a7cde5b]"]
    flow = PullRequestFlow(monkeypatch, tmp_path, github, github.credential, [failed, *similar])
    flow.read_run.failed_plans = {failed}
    monkeypatch.setattr(render, "_verified_manifest", lambda *_, **__: {"artifacts": []})
    monkeypatch.setattr(render, "_unexpired_checksums", lambda *_: {})
    if start == "automatic":
        flow.settings_row["auto_plan"] = True
        github.changed_files = [{"filename": f"{folder}/main.tf", "status": "modified"} for folder in (failed, *similar)]
        flow.read_run.changed_files = github.changed_files
        flow.pull_request("opened")
    else:
        pipeline = flow.read_run.clone / ".openci_tf" / "pipelines" / "main.yaml"
        pipeline.parent.mkdir(parents=True)
        steps = "".join(f'  - folder: "{folder}"\n' for folder in (failed, *similar))
        pipeline.write_text(f"steps:\n{steps}", encoding="utf-8")
        assert flow.comment(start)[0] == 200
    _run_to_delivery(flow, definition)

    shown = {status["context"].lower(): status["state"] for status in github.statuses}
    assert len(shown) == 3 and shown[found.context.lower()] == "failure"
    assert sorted(shown.values()) == ["failure", "success", "success"]


@pytest.mark.parametrize("start", ["list", "pipeline", "automatic"])
def test_a_stopped_run_reports_only_the_folders_it_started(
    monkeypatch: pytest.MonkeyPatch, flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any],
    start: str,
) -> None:
    """The map breaks on its first folder. Only the recorded submission shows that infra/b started."""
    _add_pipeline(flow)
    flow.read_run.broken_states = {"NormalizeFolderOutcome"}
    submission = {"execution_id": "exec-b"}
    monkeypatch.setattr(
        run_registry, "get_folder_submission", lambda _run, folder, _attempt: submission if folder == "infra/b" else None
    )

    if start == "automatic":
        flow.settings_row["auto_plan"] = True
        flow.read_run.changed_files = [{"filename": f"{folder}/main.tf", "status": "modified"} for folder in FOLDERS]
        github.changed_files = flow.read_run.changed_files
        flow.pull_request("opened")
    else:
        flow.comment("tf plan pipeline main" if start == "pipeline" else "tf plan infra/a,infra/b,infra/busy")

    assert _run_to_delivery(flow, definition) == "PipelineFailed"
    assert "RunFolders" in flow.read_run.path
    assert _states(github) == {"openci-tf/plan: infra/a": "error", "openci-tf/plan: infra/b": "error"}
