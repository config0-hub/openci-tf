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
from tests.helpers.read_outer_walk import ACCOUNT, ReadRun
from tests.unit.test_plan_summary import registry  # noqa: F401

_CHANGE = re.compile(r"`tf (?:apply|destroy)\b")
_ALLOWED = "account_alias: target\napply:\n  allow: true\ndestroy:\n  allow: true\n"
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
def test_an_allowed_folder_keeps_its_command(definition: dict[str, Any], run: ReadRun, action: str) -> None:
    run.start(definition, action=action, folders=["infra/a"])
    verb = "destroy" if action == "plan_destroy" else "apply"
    assert f"comment `tf {verb} infra/a`" in run.comments["infra/a"] and "Review only" not in run.comments["infra/a"]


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
    assert f"**Review only:** openci-tf refuses {change} of this folder, because account `{ACCOUNT}` {reason}." in body
    assert body.index("Review only") < 200 and not _CHANGE.search(body)
    # The name of an account alias is a setting of the hub. The comment does not need it.
    assert "target" not in body.split("<details>")[0]


def test_apply_and_destroy_are_decided_apart(definition: dict[str, Any], run: ReadRun) -> None:
    _settings(run, "infra/a", "account_alias: target\napply:\n  allow: true\n")
    run.start(definition, action="plan", folders=["infra/a"])
    assert "`tf apply infra/a`" in run.comments["infra/a"] and run.review_only == {}


def test_a_summary_offers_only_the_allowed_folders(definition: dict[str, Any], run: ReadRun) -> None:
    _settings(run, "infra/b", "account_alias: target\n")
    run.start(definition, action="plan", folders=_FOLDERS)
    body = run.comments["all"]
    assert "comment `tf apply infra/a`" in body and "infra/b`." not in body.split("To request an apply")[1]
    assert "- `infra/b`: `apply.allow: true` is not set in its `.openci_tf/config.yaml`." in body


@pytest.mark.parametrize("blocked", _FOLDERS)
def test_one_blocked_folder_stops_the_whole_pipeline(definition: dict[str, Any], run: ReadRun, blocked: str) -> None:
    webhook = {"repo_name": "org/repo", "commit_hash": "a" * 40, "trigger_id": "trigger", "pr_number": 1, "pipeline": "core"}
    run.start(definition, action="plan", pipeline="core", webhook_info=webhook)
    allowed = next(text for text in run.comments.values() if "Pipeline plan" in text)
    assert "`tf apply pipeline core`" in allowed and "Review only" not in allowed
    run.rows.clear()
    _settings(run, blocked, "account_alias: target\n")
    run.start(definition, action="plan", pipeline="core", webhook_info=webhook)
    body = next(text for text in run.comments.values() if "Pipeline plan" in text)
    assert "openci-tf refuses an apply of the whole pipeline while one of its folders does not allow it." in body
    assert f"- `{blocked}`: `apply.allow: true` is not set" in body and not _CHANGE.search(body)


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
        assert "Review only" not in body


def test_a_failed_check_and_a_partly_failed_run_name_no_command_either() -> None:
    text = {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n"}
    checks = [{"kind": "policy", "name": "sample", "status": "pass", "message": "ok"}]
    outcome = _outcome(review_only=["folder_not_allowed"], checks=checks)
    body = folder_comment("infra/a", outcome, text, run_succeeded=False)
    assert "Review only" in body and "Request the apply" not in body


def test_a_blocked_pipeline_still_says_what_to_do_about_a_failed_folder() -> None:
    plan = {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n"}
    failed = _outcome(folder="infra/b", status="failed", succeeded=False, error="sample")
    body = pipeline_plan_preview_comment(
        [_outcome(review_only=["folder_not_allowed"]), failed], {"infra/a": plan}, action="plan",
        steps=[["infra/a"], ["infra/b"]], pipeline="core",
    )
    assert "**Review only:**" in body and "Fix its cause and plan the whole pipeline again." in body
    assert not _CHANGE.search(body)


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
    # The account refuses the change or allows it. The comment does not know which.
    run.alias.enable_apply = enabled
    assert run.start(definition, action=action, **selected) == "Done"
    bodies = {"folder": ["infra/a"], "list": ["infra/a", "infra/b", "all"]}.get(scope, [])
    shown = [run.comments[name] for name in bodies] or [next(text for text in run.comments.values() if "ipeline" in text)]
    change, again = ("a destroy", "tf plan --destroy") if action == "plan_destroy" else ("an apply", "tf plan")
    for body in shown:
        assert "Review only" not in body and not _CHANGE.search(body)
        assert f"**Settings not read:** openci-tf could not read whether the settings allow {change} of " in body
        assert f"To see whether {change} is allowed, comment `{again} " in body
    # Only the comment is different. The result of the run stays what it is.
    assert run.run["status"] == "succeeded"


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_an_older_run_without_a_record_keeps_its_command(definition: dict[str, Any], run: ReadRun, action: str) -> None:
    """A missing record means that nothing was refused, or that an older release started the run."""
    run.start(definition, action=action, folders=["infra/a"])
    verb = "destroy" if action == "plan_destroy" else "apply"
    assert run.review_only == {} and f"`tf {verb} infra/a`" in run.comments["infra/a"]
    assert "Settings not read" not in run.comments["infra/a"]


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
            assert "**Settings not read:**" in body and not _CHANGE.search(body)
    unchanged = {_PLAN[action]: "No changes. Your infrastructure matches the configuration.\n"}
    assert "Settings not read" not in folder_comment("infra/a", outcome, unchanged, action=action)
