# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read-only PR comments must not suggest the next tf command. Grammar tests stay here."""
from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from src.core.errors import ConfigValidationError
from src.domain.command.grammar import command_for, parse_command
from src.domain.config.pipeline import parse_pipeline
from src.domain.formatters.artifacts import (
    folder_comment,
    pipeline_failure_comment,
    pipeline_plan_preview_comment,
    summary,
)
from src.platform.aws import run_registry
from src.services.render import handler as render
from src.services.webhook.run_request import github_run_request
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub
from tests.helpers.stored_run import ACCOUNT, PLAN_TEXT, FakeS3, StoredRun

_RUN = "1787000000000.abc12345"
_TOKEN = "sample-clone-token"
_CHANGES = "Plan: 1 to add, 0 to change, 0 to destroy."
_PASS = [{"status": "pass", "name": "sample rule", "message": "ok"}]
_DENY = [{"status": "deny", "name": "sample rule", "message": "not allowed"}]
_RESERVED = ["all", "confirm", "Confirm", "pipeline", "PIPELINE", "--destroy"]
_UNWRITABLE = ["confirm deadbeef", "pipeline core", "infra/a b", "infra/a,infra/b", "infra/`a", "infra/<!--a"]


def _commands(body: str) -> list[str]:
    """Return every copy-paste tf command outside run-details disclosures."""
    shown = "\n".join(line for line in body.splitlines() if not line.startswith(("**Command:**", "**Requested command:**", "- Comment")))
    return re.findall(r"`(tf [^`]+)`", shown.split("<summary>Run details and files</summary>", 1)[0])


def _meaning(command: str) -> tuple[str, list[str], str | None, int | None]:
    parsed = parse_command(command)
    assert parsed.confirm_token is None
    request = github_run_request(
        {"trigger_id": "sample", "commit_hash": HEAD_SHA, "pr_number": PR_NUMBER},
        action=parsed.effective_action, folders=parsed.folders, all_flag=parsed.all_flag, affected_flag=parsed.affected_flag,
        delivery_id="sample-delivery", pipeline=parsed.pipeline, pipeline_step=parsed.pipeline_step,
    )
    return request.action, request.folders, request.pipeline, request.pipeline_step


def _outcome(folder: str, **fields: Any) -> dict[str, Any]:
    return {"folder": folder, "account_id": ACCOUNT, "execution_id": "run.child", "status": "succeeded", "succeeded": True, **fields}


def _assert_no_operational_advice(body: str) -> None:
    assert "**Next:**" not in body
    assert "To request" not in body
    assert "Review the new plan" not in body
    assert "comment `tf " not in body
    assert _commands(body) == []


# One command for one meaning


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "apply", "destroy"])
@pytest.mark.parametrize("folder", ["infra/a", "allow", "confirmed", "pipelines/a", "infra/all", *_RESERVED, *_UNWRITABLE, "infra\\a", "é" * 97])
def test_a_folder_command_means_that_folder_or_does_not_exist(action: str, folder: str) -> None:
    command = command_for(action, folders=[folder])
    if folder in {"infra/a", "allow", "confirmed", "pipelines/a", "infra/all"}:
        assert command is not None
    if command is not None:
        assert _meaning(command) == (action, [folder], None, None)


@pytest.mark.parametrize(
    ("action", "folder", "accepted"),
    [("plan", "confirm", True), ("apply", "confirm", False), ("plan", "all", False), ("destroy", "all", False),
     ("plan", "--destroy", False), ("plan_destroy", "Pipeline", False), ("apply", "ALL", True)],
)
def test_reserved_words_follow_the_parser(action: str, folder: str, accepted: bool) -> None:
    assert (command_for(action, folders=[folder]) is not None) is accepted


@pytest.mark.parametrize("pipeline", ["core", "confirm", "pipeline", "team/core"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_pipeline_step_round_trips(action: str, pipeline: str) -> None:
    for step, meant in ((None, 1), (1, 1), (3, 3)):
        command = command_for(action, pipeline=pipeline, step=step)
        assert command is not None and _meaning(command) == (action, [], pipeline, meant)
    plan = command_for("drift" if action == "apply" else "plan_destroy", pipeline=pipeline)
    assert plan is not None and _meaning(plan)[2:] == (pipeline, None)


def test_a_pipeline_that_no_command_can_start_gets_none() -> None:
    assert command_for("apply", pipeline="all") is None
    assert command_for("plan", pipeline="core infra") is None
    assert command_for("destroy", folders=["a", "b"]) is None
    assert command_for("plan", folders=[f"f{index}" for index in range(51)]) is None


# What the comments print


def _bodies(folder: str) -> list[tuple[str, str]]:
    busy = {"status": "in_progress", "succeeded": None}
    failed = {"status": "failed", "succeeded": False, "error": "sample"}
    bodies = []
    for action in ("plan", "plan_destroy", "drift", "report"):
        for text in (_CHANGES, "no totals"):
            artifacts = {PLAN_TEXT[action]: text, "tfsec.json": '{"results":[]}'}
            for fields in ({"drift_detected": True}, {}, busy, failed, {"checks": _PASS}, {"checks": _DENY}):
                for succeeded in (True, False):
                    item = _outcome(folder, **fields)
                    bodies.append((action, folder_comment(
                        folder, item, artifacts, action=action, pipeline="core" if action == "drift" else None, run_succeeded=succeeded,
                    )))
                    bodies.append((action, summary(
                        [item], {folder: artifacts}, action=action, pipeline="core" if action == "drift" else None, run_succeeded=succeeded,
                    )))
    for action in ("apply", "destroy"):
        for failed_step in ("ValidateAndResolve", "RunFoldersSequential"):
            bodies.append((action, pipeline_failure_comment(
                action=action, failed_step=failed_step, failure_label=failed_step, folders=[folder], rows=[], reason=None, console_url=None,
            )))
    return bodies


@pytest.mark.parametrize("folder", ["infra/a", "confirmed", *_RESERVED, *_UNWRITABLE, "x" * 190])
def test_read_only_comments_suggest_no_tf_command(folder: str) -> None:
    for _action, body in _bodies(folder):
        _assert_no_operational_advice(body)


@pytest.mark.parametrize("folder", ["all", "pipeline", "infra/a b"])
def test_unnameable_folders_still_post_facts_without_commands(folder: str) -> None:
    body = folder_comment(folder, _outcome(folder), {"tf/plan.out": _CHANGES}, action="plan")
    _assert_no_operational_advice(body)
    destroy = folder_comment(folder, _outcome(folder), {"destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy."}, action="plan_destroy")
    _assert_no_operational_advice(destroy)
    for action in ("apply", "destroy"):
        stopped = pipeline_failure_comment(
            action=action, failed_step="RunFoldersSequential", failure_label="x", folders=[folder], rows=[], reason=None, console_url=None,
        )
        _assert_no_operational_advice(stopped)


def test_a_backslash_is_not_sent_to_a_pipeline_that_refuses_it() -> None:
    with pytest.raises(ConfigValidationError):
        parse_pipeline("steps:\n  - folder: 'infra\\a'\n")
    assert parse_pipeline("steps:\n  - folder: all\n  - folder: 'infra/a b'\n  - folder: 'a,b'\n").steps
    body = folder_comment("infra\\a", _outcome("infra\\a"), {"tf/plan.out": _CHANGES}, action="plan")
    _assert_no_operational_advice(body)
    assert "**Review only:**" not in body or "tf apply" not in body


def test_a_list_still_shows_the_summary_table() -> None:
    texts = {folder: {"tf/plan.out": _CHANGES} for folder in ("infra/a", "infra/b", "infra/c d")}
    body = summary([_outcome(folder) for folder in texts], texts, action="plan")
    assert "| Folder | Setup | Plan |" in body
    _assert_no_operational_advice(body)


def test_several_destroy_plans_stay_on_one_summary_without_commands() -> None:
    texts = {folder: {"destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy."} for folder in ("a", "b")}
    both = summary([_outcome(folder) for folder in texts], texts, action="plan_destroy")
    _assert_no_operational_advice(both)


def test_a_pipeline_named_confirm_keeps_preview_evidence_only() -> None:
    stopped = pipeline_failure_comment(
        action="apply", failed_step="RunFoldersSequential", failure_label="x", folders=["all"], rows=[], reason=None,
        console_url=None, pipeline="confirm", pipeline_step=2,
    )
    _assert_no_operational_advice(stopped)
    preview = pipeline_plan_preview_comment(
        [_outcome("all"), _outcome("confirm")], {name: {"tf/plan.out": _CHANGES} for name in ("all", "confirm")},
        steps=[["all"], ["confirm"]], pipeline="confirm", last_step=1,
    )
    _assert_no_operational_advice(preview)
    assert "Step 1/2" in preview and "Step 2/2" in preview


# Plan checks, through the real handler


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    for name, value in {"AWS_REGION": "us-east-1", "LOCKS_TABLE_NAME": "locks", "TMP_BUCKET_NAME": "tmp",
                        "RUN_REGISTRY_TABLE_NAME": "registry"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(render, "get_github_token", lambda _path: _TOKEN)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render.UnmergedApplyLookup, "for_run_folder", lambda *_: None)
    statuses: list[str] = []
    monkeypatch.setattr(run_registry, "put_folder_record", lambda **_: None)
    monkeypatch.setattr(run_registry, "update_run_status", lambda *args, **fields: statuses.append(str(fields.get("status") or args[1])))
    github, bucket = FakeGitHub(monkeypatch, pat=_TOKEN), FakeS3(monkeypatch)

    def post(action: str, folders: dict[str, str], *, rules: bool) -> tuple[dict[str, str], str]:
        rows, outcomes, skipped = {}, [], []
        text = "Plan: 0 to add, 0 to change, 1 to destroy." if action == "plan_destroy" else _CHANGES
        for folder, result in folders.items():
            if result == "busy":
                skipped.append({"folder": folder, "account_id": ACCOUNT, "status": "in_progress"})
                continue
            error = {"deny": "saved plan checks denied this plan", "broken": "sample provider error"}.get(result)
            stored = StoredRun(bucket, action, _RUN, folder, {PLAN_TEXT[action]: text}, error=error)
            checks = {"pass": _PASS, "deny": _DENY}.get(result)
            rows[folder] = stored.row(**({"checks": checks} if rules and checks else {}))
            outcomes.append(stored.outcome)
        monkeypatch.setattr(run_registry, "get_folder_record", lambda _run, folder: rows.get(folder))
        monkeypatch.setattr(run_registry, "get_run_review_only", lambda _run: {})
        render.handler({
            "action": action, "run_id": _RUN, "folders": list(folders), "outcomes": outcomes, "skipped": skipped,
            "settings": {"ssm_openci_tf_github_token": "/sample/token"},
            "webhook_info": {"repo_name": REPO, "pr_number": PR_NUMBER, "commit_hash": HEAD_SHA, "comment_body": "tf plan sample"},
        }, None)
        bodies = github.bodies("pat-owner")
        by_folder = dict(zip([item["folder"] for item in [*outcomes, *skipped]], bodies))
        if len(folders) > 1:
            by_folder["list"] = bodies[-1]
        return by_folder, statuses[-1]

    return post


_RESULTS = {
    "all pass": {"infra/a": "pass", "infra/c": "pass"},
    "denied": {"infra/a": "pass", "infra/b": "deny", "infra/c": "pass"},
    "broken": {"infra/a": "pass", "infra/b": "broken", "infra/c": "pass"},
    "busy": {"infra/a": "pass", "infra/b": "busy", "infra/c": "pass"},
}


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
@pytest.mark.parametrize("rules", [True, False])
@pytest.mark.parametrize("result", list(_RESULTS))
def test_rendered_plan_comments_carry_no_apply_commands(run: Any, action: str, rules: bool, result: str) -> None:
    bodies, status = run(action, _RESULTS[result], rules=rules)
    assert status == {"all pass": "succeeded", "busy": "skipped"}.get(result, "failed")
    for body in bodies.values():
        _assert_no_operational_advice(body)
    usable = status == "succeeded" or not rules
    if not usable and result != "busy":
        assert "its whole run succeeded" in bodies["list"] or "This plan cannot be used" in bodies["list"]


@pytest.mark.parametrize("others", [{}, {"infra/a": "deny"}])
@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_a_denied_folder_still_posts_checks_without_apply_offer(run: Any, action: str, others: dict[str, str]) -> None:
    bodies, status = run(action, {"infra/b": "deny", **others}, rules=True)
    assert status == "failed" and "not allowed" in bodies["infra/b"]
    for body in bodies.values():
        _assert_no_operational_advice(body)


def test_only_a_pipeline_run_is_called_a_pipeline() -> None:
    def body(pipeline: str | None) -> str:
        return pipeline_failure_comment(
            action="apply", failed_step="RunFolders", failure_label="RunFolders", folders=["infra/a"], rows=[], reason=None,
            console_url=None, pipeline=pipeline,
        )

    assert "openci-tf run failed at RunFolders." in body(None) and "pipeline" not in body(None)
    assert "openci-tf pipeline failed at RunFolders." in body("core")