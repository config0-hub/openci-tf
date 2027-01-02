# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A plan names no apply or destroy command that the settings of its account or folder refuse."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.core.models import FolderConfig
from src.domain.accounts.aliases import AccountAlias
from src.domain.formatters.artifacts import folder_comment, pipeline_plan_preview_comment, summary
from src.domain.intent.gates import disabled_gates
from src.platform.aws import run_registry
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.read_outer_walk import ACCOUNT, RUN_ID, ReadRun
from tests.unit.test_plan_summary import registry  # noqa: F401

_APPLY_PROMPT = re.compile(r"comment `tf (?:apply|destroy)\b")
_REVIEW_ONLY = "**Review only:**"
_SETTINGS_NOT_READ = "**Settings not read:**"
_ALLOWED = "account_alias: target\napply:\n  allow: true\ndestroy:\n  allow: true\n"


def _publication_archive(run: ReadRun) -> str:
    pending = run._publication_pending.get(RUN_ID)
    if not pending:
        return ""
    return run._bundle_bytes.get(str(pending["bundle_s3_uri"]), b"").decode("utf-8")


def _settings_unread(body: str, change: str, *, target: str) -> None:
    assert (
        f"{_SETTINGS_NOT_READ} openci-tf could not read whether the settings allow {change} of {target}, "
        "so this comment names no command for it."
    ) in body


def _no_apply_advice(body: str) -> None:
    """Read-only PR text must not tell the reader to comment an apply, destroy or replan."""
    assert "**Next:**" not in body
    assert "To see whether" not in body
    assert "Fix its cause" not in body
    assert "Request the apply" not in body
    assert not _APPLY_PROMPT.search(body)


def _posted_pipeline_preview(run: ReadRun) -> str:
    """Prefer the GitHub comment the delivery walk posts; fall back to the deferred bundle."""
    for key, text in run.comments.items():
        if "ipeline plan" in text:
            return text
    archive = _publication_archive(run)
    if "ipeline plan" in archive:
        return archive
    return next(text for text in run.comments.values() if "ipeline" in text)


_FOLDERS = ["infra/a", "infra/b"]
_PLAN = {"plan": "tf/plan.out", "plan_destroy": "destroy.plan.out", "report": "tf/plan.out"}


@pytest.fixture(scope="module")
def definition() -> dict[str, Any]:
    return render_read_outer_definition()


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ReadRun:
    run = ReadRun(monkeypatch, tmp_path, _FOLDERS)
    run.alias.enable_apply, run.alias.poweruser_role_name = True, "openci-tf-executor-poweruser"
    for folder in _FOLDERS:
        _settings(run, folder, _ALLOWED)
    pipeline = tmp_path / ".openci_tf" / "pipelines" / "core.yaml"
    pipeline.parent.mkdir(parents=True)
    pipeline.write_text("steps:\n  - folder: infra/a\n  - folder: infra/b\n", encoding="utf-8")
    return run


def _settings(run: ReadRun, folder: str, text: str) -> None:
    (run.clone / folder / ".openci_tf" / "config.yaml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_an_allowed_folder_posts_no_refusal_notice(definition: dict[str, Any], run: ReadRun, action: str) -> None:
    run.start(definition, action=action, folders=["infra/a"])
    body = run.comments["infra/a"]
    assert _REVIEW_ONLY not in body and _SETTINGS_NOT_READ not in body
    _no_apply_advice(body)
    assert run.review_only == {}
    assert run.run["status"] == "succeeded"


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
@pytest.mark.parametrize(
    ("enabled", "role", "reason"),
    [(False, "openci-tf-executor-poweruser", "does not allow apply or destroy"), (True, None, "has no role for apply and destroy")],
)
def test_a_blocked_account_is_told_up_front(
    definition: dict[str, Any], run: ReadRun, action: str, enabled: bool, role: str | None, reason: str
) -> None:
    run.alias.enable_apply, run.alias.poweruser_role_name = enabled, role
    run.start(definition, action=action, folders=["infra/a"])
    body = run.comments["infra/a"]
    change = "a destroy" if action == "plan_destroy" else "an apply"
    assert f"{_REVIEW_ONLY} openci-tf refuses {change} of this folder, because account `{ACCOUNT}` {reason}." in body
    assert body.index(_REVIEW_ONLY) < 400
    _no_apply_advice(body)
    assert "target" not in body.split("<details>")[0]


def test_apply_and_destroy_are_decided_apart(definition: dict[str, Any], run: ReadRun) -> None:
    _settings(run, "infra/a", "account_alias: target\napply:\n  allow: true\n")
    run.start(definition, action="plan", folders=["infra/a"])
    assert _REVIEW_ONLY not in run.comments["infra/a"] and run.review_only == {}


def test_a_summary_lists_allowed_folders_and_refuses_blocked_ones(definition: dict[str, Any], run: ReadRun) -> None:
    _settings(run, "infra/b", "account_alias: target\n")
    run.start(definition, action="plan", folders=_FOLDERS)
    body = run.comments["all"]
    assert "`infra/a`" in body
    assert "- `infra/b`: `apply.allow: true` is not set in its `.openci_tf/config.yaml`." in body
    assert _REVIEW_ONLY in body
    _no_apply_advice(body)


@pytest.mark.parametrize("blocked", _FOLDERS)
def test_one_blocked_folder_stops_the_whole_pipeline(definition: dict[str, Any], run: ReadRun, blocked: str) -> None:
    webhook = {"repo_name": "org/repo", "commit_hash": "a" * 40, "trigger_id": "trigger", "pr_number": 1, "pipeline": "core"}
    run.start(definition, action="plan", pipeline="core", webhook_info=webhook)
    allowed = _posted_pipeline_preview(run)
    assert "whole pipeline" not in allowed
    run.rows.clear()
    run.comments.clear()
    _settings(run, blocked, "account_alias: target\n")
    run.start(definition, action="plan", pipeline="core", webhook_info=webhook)
    body = _posted_pipeline_preview(run)
    assert "openci-tf refuses an apply of the whole pipeline while one of its folders does not allow it." in body
    assert f"- `{blocked}`: `apply.allow: true` is not set" in body
    _no_apply_advice(body)


def _outcome(action: str = "plan", **fields: Any) -> dict[str, Any]:
    return {"folder": "infra/a", "account_id": ACCOUNT, "status": "succeeded", "succeeded": True, **fields}


@pytest.mark.parametrize("action", ["plan", "plan_destroy", "report"])
def test_a_plan_without_changes_needs_no_notice(action: str) -> None:
    text = {_PLAN[action]: "No changes. Your infrastructure matches the configuration.\n"}
    outcome = _outcome(review_only=["account_disabled"])
    for body in (
        folder_comment("infra/a", outcome, text, action=action),
        summary([outcome], {"infra/a": text}, action=action),
        pipeline_plan_preview_comment([outcome], {"infra/a": text}, action="plan", steps=[["infra/a"]], pipeline="core"),
    ):
        assert _REVIEW_ONLY not in body


def test_a_failed_check_and_a_partly_failed_run_name_no_command_either() -> None:
    text = {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n"}
    checks = [{"kind": "policy", "name": "sample", "status": "pass", "message": "ok"}]
    outcome = _outcome(review_only=["folder_not_allowed"], checks=checks)
    body = folder_comment("infra/a", outcome, text, run_succeeded=False)
    assert _REVIEW_ONLY in body
    _no_apply_advice(body)


def test_a_blocked_pipeline_preview_still_shows_a_failed_folder() -> None:
    plan = {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n"}
    failed = _outcome(folder="infra/b", status="failed", succeeded=False, error="sample")
    body = pipeline_plan_preview_comment(
        [_outcome(review_only=["folder_not_allowed"]), failed], {"infra/a": plan}, action="plan",
        steps=[["infra/a"], ["infra/b"]], pipeline="core",
    )
    assert _REVIEW_ONLY in body
    assert "whole pipeline while one of its folders does not allow it" in body
    assert "| 2/2 | `infra/b` | ❌ failed |" in body
    _no_apply_advice(body)


def test_the_refusals_are_the_ones_of_the_real_gate() -> None:
    config = FolderConfig(account_alias="prod")
    account = AccountAlias(ACCOUNT, "reader", None, "openci-tf-0123456789abcdef", 3600, False)
    assert list(disabled_gates("apply", "infra/a", config, account)) == ["account_disabled", "folder_not_allowed"]


def test_the_record_is_kept_apart_from_the_run_that_the_api_returns(registry: Any) -> None:  # noqa: F811
    run_registry.put_run_review_only("1.a", {"infra/a": ["account_disabled"]})
    assert run_registry.get_run_review_only("1.a") == {"infra/a": ["account_disabled"]}
    assert run_registry.get_run_review_only("1.b") == {} and run_registry.get_run("1.a") is None
    assert run_registry.list_folder_records("1.a") == []


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("scope", ["folder", "list", "pipeline"])
@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_an_unreadable_record_names_no_command_and_invents_no_reason(
    definition: dict[str, Any], run: ReadRun, monkeypatch: pytest.MonkeyPatch, action: str, scope: str, enabled: bool
) -> None:
    def denied(_run: str) -> dict[str, list[str]]:
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetItem")

    monkeypatch.setattr(run_registry, "get_run_review_only", denied)
    webhook = {"repo_name": "org/repo", "commit_hash": "a" * 40, "trigger_id": "trigger", "pr_number": 1}
    selected = {"pipeline": "core", "webhook_info": {**webhook, "pipeline": "core"}} if scope == "pipeline" else {
        "folders": _FOLDERS if scope == "list" else ["infra/a"]
    }
    run.alias.enable_apply = enabled
    assert run.start(definition, action=action, **selected) == "Done"
    change = "a destroy" if action == "plan_destroy" else "an apply"
    if scope == "pipeline":
        bodies = [("the whole pipeline", _posted_pipeline_preview(run))]
    else:
        bodies = [
            (name, run.comments[name])
            for name in {"folder": ["infra/a"], "list": ["infra/a", "infra/b", "all"]}[scope]
        ]
    for name, body in bodies:
        assert _REVIEW_ONLY not in body
        _no_apply_advice(body)
        if scope == "list" and name == "all":
            _settings_unread(body, change, target="`infra/a`, `infra/b`")
        elif scope == "pipeline":
            _settings_unread(body, change, target="the whole pipeline")
        else:
            _settings_unread(body, change, target=f"`{name}`")
    assert run.run["status"] == "succeeded"


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_an_older_run_without_a_record_posts_no_gate_block(definition: dict[str, Any], run: ReadRun, action: str) -> None:
    """A missing record means that nothing was refused, or that an older release started the run."""
    run.start(definition, action=action, folders=["infra/a"])
    body = run.comments["infra/a"]
    assert run.review_only == {}
    assert _SETTINGS_NOT_READ not in body and _REVIEW_ONLY not in body
    _no_apply_advice(body)


@pytest.mark.parametrize("fields", [
    {"checks": [{"kind": "policy", "name": "sample", "status": "deny", "message": "no"}]},
    {"checks": [{"kind": "policy", "name": "sample", "status": "pass", "message": "ok"}]},
    {},
], ids=["denied", "checked", "plain"])
@pytest.mark.parametrize("action", ["plan", "plan_destroy", "report"])
def test_unread_settings_never_name_a_change(action: str, fields: dict[str, Any]) -> None:
    text = {_PLAN[action]: "Plan: 1 to add, 0 to change, 0 to destroy.\n"}
    outcome = _outcome(review_unread=True, **fields)
    for succeeded in (True, False):
        for body in (
            folder_comment("infra/a", outcome, text, action=action, run_succeeded=succeeded),
            summary([outcome], {"infra/a": text}, action=action, run_succeeded=succeeded),
        ):
            assert _SETTINGS_NOT_READ in body and "names no command for it" in body
            _no_apply_advice(body)
    unchanged = {_PLAN[action]: "No changes. Your infrastructure matches the configuration.\n"}
    assert "Settings not read" not in folder_comment("infra/a", outcome, unchanged, action=action)