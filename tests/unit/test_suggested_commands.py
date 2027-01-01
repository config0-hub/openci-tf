# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A comment suggests only a command that the webhook accepts, and that means exactly what the comment says."""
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
    """Return every command that a reader can copy, without the line that repeats the request."""
    shown = "\n".join(line for line in body.splitlines() if not line.startswith(("**Command:**", "**Requested command:**", "- Comment")))
    return re.findall(r"`(tf [^`]+)`", shown.split("<summary>Run details and files</summary>", 1)[0])


def _meaning(command: str) -> tuple[str, list[str], str | None, int | None]:
    """Follow one comment through the parser and the request builder of the webhook."""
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
    """Every result that names a next command for one folder, with the kind of its run."""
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
def test_every_printed_command_targets_the_folder_of_its_comment(folder: str) -> None:
    printed = 0
    for action, body in _bodies(folder):
        assert "deadbeef`" not in body or folder == "confirm deadbeef"
        for command in _commands(body):
            kind, folders, pipeline, _ = _meaning(command)
            printed += 1
            if kind == "drift":
                assert pipeline == "core"
            elif kind == "report":
                assert action == "report"
            else:
                assert folders == [folder] and pipeline is None, command
    assert printed


@pytest.mark.parametrize("folder", ["all", "pipeline", "infra/a b"])
def test_a_folder_without_a_command_gets_a_way_that_works(folder: str) -> None:
    body = folder_comment(folder, _outcome(folder), {"tf/plan.out": _CHANGES}, action="plan")
    assert _commands(body) == []
    only = f"through a pipeline that lists only this folder, because no direct command can name `{folder}`"
    assert f"To request this apply, plan and then apply it {only}" in body
    destroy = folder_comment(folder, _outcome(folder), {"destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy."}, action="plan_destroy")
    assert f"To request this destroy, plan and then destroy it {only}" in destroy
    for action, first in (("apply", "plan it"), ("destroy", "plan the destroy of it")):
        stopped = pipeline_failure_comment(
            action=action, failed_step="RunFoldersSequential", failure_label="x", folders=[folder], rows=[], reason=None, console_url=None,
        )
        assert f"then {first} {only}. Review the new plan, then request the {action} the same way." in stopped


def test_a_backslash_is_not_sent_to_a_pipeline_that_refuses_it() -> None:
    with pytest.raises(ConfigValidationError):
        parse_pipeline("steps:\n  - folder: 'infra\\a'\n")
    assert parse_pipeline("steps:\n  - folder: all\n  - folder: 'infra/a b'\n  - folder: 'a,b'\n").steps
    body = folder_comment("infra\\a", _outcome("infra\\a"), {"tf/plan.out": _CHANGES}, action="plan")
    assert _commands(body) == [] and "neither a command nor a pipeline can name `infra\\a`" in body
    assert "through a pipeline" not in body


def test_a_list_leaves_out_only_the_folder_that_cannot_be_named() -> None:
    texts = {folder: {"tf/plan.out": _CHANGES} for folder in ("infra/a", "infra/b", "infra/c d")}
    body = summary([_outcome(folder) for folder in texts], texts, action="plan")
    assert _commands(body) == ["tf apply infra/a,infra/b"]
    assert "plan and then apply it through a pipeline that lists only this folder, because no direct command can name `infra/c d`" in body


def test_several_destroys_are_requested_one_by_one() -> None:
    texts = {folder: {"destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy."} for folder in ("a", "b")}
    both = summary([_outcome(folder) for folder in texts], texts, action="plan_destroy")
    assert _commands(both) == [] and "A destroy takes one folder" in both
    one = summary([_outcome("a")], texts, action="plan_destroy")
    assert _commands(one) == ["tf destroy a"]


def test_a_pipeline_named_confirm_keeps_its_step_number() -> None:
    stopped = pipeline_failure_comment(
        action="apply", failed_step="RunFoldersSequential", failure_label="x", folders=["all"], rows=[], reason=None,
        console_url=None, pipeline="confirm", pipeline_step=2,
    )
    assert _commands(stopped) == ["tf plan pipeline confirm", "tf apply pipeline confirm step 2"]
    preview = pipeline_plan_preview_comment(
        [_outcome("all"), _outcome("confirm")], {name: {"tf/plan.out": _CHANGES} for name in ("all", "confirm")},
        steps=[["all"], ["confirm"]], pipeline="confirm", last_step=1,
    )
    assert "continue with `tf apply pipeline confirm step 2` for `confirm`" in preview
    for command in _commands(preview):
        if command != "tf plan":  # The preview names it as a kind of run, not as the next command.
            assert _meaning(command)[2] == "confirm"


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
        """Post one run. Each folder passes, is denied, breaks, or is held by another run."""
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
def test_a_passing_folder_is_offered_only_what_the_gate_accepts(run: Any, action: str, rules: bool, result: str) -> None:
    """With plan checks, the gate needs a run that succeeded as a whole. Without them, a folder is enough."""
    bodies, status = run(action, _RESULTS[result], rules=rules)
    assert status == {"all pass": "succeeded", "busy": "skipped"}.get(result, "failed")
    verb = "destroy" if action == "plan_destroy" else "apply"
    usable = status == "succeeded" or not rules
    for folder in ("infra/a", "infra/c"):
        assert [_meaning(command)[:2] for command in _commands(bodies[folder])] == [(verb if usable else action, [folder])]
    offered = [_meaning(command)[:2] for command in _commands(bodies["list"])]
    both = ["infra/a", "infra/c"]
    if result == "busy":
        assert offered.pop(0) == (action, ["infra/b"])
    if not usable:
        assert offered == [(action, both)]
        assert "its whole run succeeded" in bodies["list"] and "its whole run succeeded" in bodies["infra/a"]
    else:
        assert offered == ([] if verb == "destroy" else [("apply", both)])


@pytest.mark.parametrize("others", [{}, {"infra/a": "deny"}])
@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_a_denied_folder_is_never_offered_an_apply(run: Any, action: str, others: dict[str, str]) -> None:
    bodies, status = run(action, {"infra/b": "deny", **others}, rules=True)
    assert status == "failed" and "not allowed" in bodies["infra/b"]
    for body in bodies.values():
        assert all(_meaning(command)[0] == action for command in _commands(body))
    assert [_meaning(command)[1] for command in _commands(bodies["infra/b"])] == [["infra/b"]]


@pytest.mark.parametrize(("action", "first"), [("apply", "plan it"), ("destroy", "plan the destroy of it")])
def test_recovery_of_a_folder_named_confirm_plans_once_through_its_pipeline(action: str, first: str) -> None:
    """A command can plan the folder, but none can apply it. The pipeline file is a new commit, so it needs its own plan."""
    stopped = pipeline_failure_comment(
        action=action, failed_step="RunFoldersSequential", failure_label="x", folders=["confirm"], rows=[], reason=None, console_url=None,
    )
    assert (
        f"then {first} through a pipeline that lists only this folder, because no direct {action} command can name `confirm`. "
        f"Review the new plan, then request the {action} the same way."
    ) in stopped
    assert "plan and then" not in stopped and _commands(stopped) == []


def test_only_a_pipeline_run_is_called_a_pipeline() -> None:
    def body(pipeline: str | None) -> str:
        return pipeline_failure_comment(
            action="apply", failed_step="RunFolders", failure_label="RunFolders", folders=["infra/a"], rows=[], reason=None,
            console_url=None, pipeline=pipeline,
        )

    assert "openci-tf run failed at RunFolders." in body(None) and "pipeline" not in body(None)
    assert "openci-tf pipeline failed at RunFolders." in body("core")
