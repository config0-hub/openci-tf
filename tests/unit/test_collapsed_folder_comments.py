# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Focused tests for collapsed per-folder PR comments and unified report layout."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.domain.formatters.artifacts import (
    bound_comment,
    folder_comment,
    metadata_section,
    pending_plan_comment,
    pending_summary,
    summary,
)
from src.services.render import handler as render_handler
from src.services.resolve import validate_and_resolve as resolve

_ACCOUNT = "123456789012"
_FULL_SHA = "a" * 40
_CLONE_TOKEN = "/openci-tf/clone-token/test"
_GITHUB_URL = "https://github.com/org/repo.git"


def _outcome(**overrides):
    base = {"folder": "infra/a", "account_id": _ACCOUNT, "status": "succeeded", "succeeded": True}
    base.update(overrides)
    return base


def _artifacts():
    return {
        "init.out": "Terraform has been successfully initialized!",
        "validate.out": "Success! The configuration is valid.",
        "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
        "tfsec.json": '{"results":[]}',
        "infracost.json": '{"totalMonthlyCost":"0"}',
    }


@pytest.mark.parametrize(
    ("outcome", "needle"),
    [
        (_outcome(status="in_progress", reply="Run already in progress (exec other)."), "Another run holds this folder"),
        (_outcome(status="infrastructure_error", error="engine failed"), "### ❌ Plan failed for `infra/a`"),
        (_outcome(credential_expired=True), "### ❌ Plan failed for `infra/a`"),
        (_outcome(succeeded=False, error="step failed"), "### ❌ Plan failed for `infra/a`"),
        (_outcome(), "✅ +0 ~0 -0"),
    ],
)
def test_folder_comment_shows_each_terminal_outcome_before_any_disclosure(outcome, needle):
    rendered = folder_comment("infra/a", outcome, _artifacts(), action="plan", commit_hash=_FULL_SHA)
    assert needle in rendered
    assert rendered.count("<details>") == rendered.count("</details>")


def _assert_contiguous_markdown_table(segment: str) -> None:
    rows = [line for line in segment.splitlines() if line.startswith("|")]
    assert len(rows) >= 3
    start = segment.index(rows[0])
    end = segment.index(rows[-1]) + len(rows[-1])
    assert "\n\n" not in segment[start:end]


def test_failed_folder_comment_keeps_matcher_headline_and_hides_error_until_disclosure():
    rendered = folder_comment(
        "infra/a",
        _outcome(succeeded=False, error="boom"),
        _artifacts(),
        action="plan",
        commit_hash=_FULL_SHA,
    )
    visible = rendered.split("<details>", 1)[0]
    assert visible.startswith("### ❌ Plan failed for `infra/a`\n")
    assert "## Plan of" not in visible
    assert visible.count("### ") == 1
    assert "| `infra/a` |" in visible
    assert "❌ failed" in visible
    _assert_contiguous_markdown_table(visible)
    assert "boom" not in visible
    assert "boom" in rendered
    assert "It changed no resources." in rendered


@pytest.mark.parametrize("action", ["plan", "drift", "report"])
def test_failed_folder_uses_one_title_and_contiguous_table(action):
    rendered = folder_comment(
        "infra/a",
        _outcome(succeeded=False, error="boom", status="failed"),
        _artifacts(),
        action=action,
        commit_hash=_FULL_SHA,
    )
    visible = rendered.split("<details>", 1)[0]
    assert visible.startswith("### ❌")
    assert "\n## " not in visible
    _assert_contiguous_markdown_table(visible)


def test_busy_folder_is_skipped_and_leaves_nothing_pending():
    rendered = folder_comment(
        "infra/a", _outcome(status="in_progress", reply="Run already in progress (exec other)."), {}, action="plan"
    )
    assert "Another run holds this folder" in rendered
    assert "**Next:**" not in rendered


def test_folder_name_cannot_add_html():
    folder = "infra/<bad>"
    rendered = folder_comment(folder, _outcome(folder=folder), _artifacts(), commit_hash=_FULL_SHA)
    assert "infra/&lt;bad&gt;" in rendered
    checked = folder_comment(
        folder,
        _outcome(folder=folder, checks=[{"status": "deny", "name": "rule", "message": "no"}]),
        _artifacts(),
    )
    assert "deny | infra/&lt;bad&gt; | rule | no" in checked


def test_folder_comment_requires_account_id():
    with pytest.raises(ValueError, match="missing or invalid account_id"):
        folder_comment("infra/a", {"status": "succeeded"}, _artifacts())


def test_pending_plan_comment_is_one_line():
    rendered = pending_plan_comment("infra/a", _ACCOUNT, _FULL_SHA, "plan")
    assert rendered == "⏳ Planning: `infra/a` at `aaaaaaa`"


def test_pending_summary_shows_a_busy_folder_as_skipped():
    rendered = pending_summary(
        [{"folder": "infra/a", "account_id": _ACCOUNT}],
        [{"folder": "infra/b", "account_id": "210987654321", "status": "in_progress"}],
    )
    assert rendered.startswith("⏳ Planning: 1 folder")
    assert "| `infra/a` | ⏳ | ⏳ | ⏳ | — |" in rendered
    assert "| `infra/b` | ⏳ | ⏭️ blocked | ⏳ | — |" in rendered


def test_summary_lists_failures_before_clean_folders():
    rendered = summary(
        [
            _outcome(folder="infra/good"),
            {"folder": "infra/bad", "account_id": _ACCOUNT, "status": "infrastructure_error"},
            {"folder": "config", "status": "infrastructure_error"},
        ],
        {"infra/good": _artifacts()},
    )
    assert "| Folder | Setup | Plan | Security | Cost |" in rendered
    assert rendered.index("`infra/bad`") < rendered.index("`infra/good`")
    assert "❌ failed" in rendered


def test_bound_comment_preserves_collapsed_summary_and_balanced_details():
    tag = "#openci-tf:::tag::folder-infra/a"
    body = folder_comment("infra/a", _outcome(), {
        **_artifacts(),
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n" + ("+ resource aws_instance.probe\n" * 20_000),
        "infracost.json": json.dumps({"totalMonthlyCost": "5.73", "projects": []}),
    })
    rendered = bound_comment(body, max_chars=8_000, suffix=f"\n\n{tag}")
    assert len(rendered) <= 8_000
    assert rendered.count(tag) == 1
    assert "Plan ✅ +1 ~0 -0" in rendered
    assert rendered.count("```") % 2 == 0
    assert rendered.lower().count("<details>") == rendered.lower().count("</details>")


def test_metadata_section_omits_removed_after_acknowledgement_text():
    block = metadata_section(
        action="apply",
        requested_comment_body="tf apply infra/a",
        confirmation_comment_body="tf apply confirm secret-token",
        run_id="run-apply",
        commit_hash=_FULL_SHA,
        comments_removed=True,
        account_id=_ACCOUNT,
    )
    assert "<summary>Run details and files</summary>" in block
    assert "removed after acknowledgement" not in block
    assert "secret-token" not in block


def test_resolve_attaches_account_id_to_map_items_and_skipped(monkeypatch):
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setattr(resolve.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: object()))
    monkeypatch.setattr(resolve, "get_github_token", lambda _: "token")
    monkeypatch.setattr(resolve, "resolve_rules", lambda *_, **__: (None, None))
    monkeypatch.setattr(resolve, "shallow_clone", lambda *_args, **_kwargs: "clone")
    monkeypatch.setattr(resolve, "cleanup_clone", lambda _: None)
    monkeypatch.setattr(resolve, "validate_reserved_package_names", lambda _: None)
    monkeypatch.setattr(resolve, "load_account_alias", lambda _: SimpleNamespace(account_id=_ACCOUNT, role_name="target", poweruser_role_name=None, external_id="openci-tf-6be00970ed31c57d", max_ttl=3600))
    monkeypatch.setattr(
        resolve,
        "resolve_outer_state",
        lambda *_, **__: {"folder_configs": {"infra/a": {"account_alias": "target"}}, "upstream_urls": {"tofu": "https://example/tofu"}},
    )
    monkeypatch.setattr(resolve.run_lock, "acquire", lambda *_: None)
    launched = resolve.handler({
        "action": "plan",
        "folders": ["infra/a"],
        "all_flag": False,
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "trigger_id": "trigger", "comment_body": "tf plan infra/a", "commit_hash": _FULL_SHA},
        "settings": {"git_url": _GITHUB_URL, "ssm_openci_tf_github_token": _CLONE_TOKEN, "upstream_urls": {"tofu": "https://example/tofu"}},
    }, None)
    assert launched["map_items"][0]["account_id"] == _ACCOUNT

    from src.core.errors import LockHeldError

    monkeypatch.setattr(resolve.run_lock, "acquire", lambda *_: (_ for _ in ()).throw(LockHeldError("run already in progress (exec other)")))
    skipped = resolve.handler({
        "action": "plan",
        "folders": ["infra/a"],
        "all_flag": False,
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "trigger_id": "trigger", "comment_body": "tf plan infra/a", "commit_hash": _FULL_SHA},
        "settings": {"git_url": _GITHUB_URL, "ssm_openci_tf_github_token": _CLONE_TOKEN, "upstream_urls": {"tofu": "https://example/tofu"}},
    }, None)
    assert skipped["skipped"][0]["account_id"] == _ACCOUNT


def test_render_placeholder_appends_metadata_with_account(monkeypatch):
    monkeypatch.setattr(render_handler, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render_handler, "GitHubClient", lambda _: SimpleNamespace())
    comments = []
    monkeypatch.setattr(
        render_handler,
        "_delete_and_repost",
        lambda *_args, **kwargs: comments.append((_args[3], _args[5])) or 1,
    )
    render_handler.handler({
        "placeholder": True,
        "action": "plan",
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "commit_hash": _FULL_SHA},
        "settings": {"ssm_openci_tf_github_token": _CLONE_TOKEN},
        "map_items": [{"folder": "infra/a", "account_id": _ACCOUNT}],
        "skipped": [],
    }, None)
    body = comments[0][0]
    assert "<summary>Run details and files</summary>" in body
    assert "### openci-tf command" not in body
    assert f"- Account: `{_ACCOUNT}`" in body
    assert body.startswith("⏳ Planning: `infra/a` at `aaaaaaa`")
