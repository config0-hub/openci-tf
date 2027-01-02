# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pipeline plan focus mode: skip security/cost and render plan-only previews."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from src.domain.cmd_builder.script_generator import ScriptParams, render
from src.domain.config.outer_state import _pipeline_steps
from src.domain.config.pipeline import flatten_pipeline_folders, load_pipeline
from src.domain.formatters.artifacts import pipeline_plan_preview_comment
from src.platform.aws.run_registry.step_index import registry_step_index_from_state
from src.services.render import handler as render_handler
from src.services.resolve.validate_and_resolve import _folder_step_indexes


def test_pipeline_plan_script_omits_tfsec_and_infracost():
    script = render(
        ScriptParams(
            "plan",
            "lambda",
            pipeline_plan_focus=True,
        )
    )
    assert "tfsec" not in script
    assert "infracost" not in script


def test_regular_plan_script_still_runs_tfsec_and_infracost():
    script = render(ScriptParams("plan", "lambda"))
    assert "tfsec" in script
    assert "infracost" in script


def test_pipeline_plan_preview_orders_steps_and_omits_report_sections():
    folder_a = "terraform/primary/ap-northeast-1/05-s3-bucket"
    folder_b = "terraform/primary/ap-northeast-1/04-cloudwatch-log-group"
    artifacts = {
        folder_a: {
            "tf/plan.out": "Plan: 3 to add, 0 to change, 0 to destroy\n+ resource aws_s3_bucket.this",
        },
        folder_b: {
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy\n+ resource aws_cloudwatch_log_group.this",
        },
    }
    outcomes = [
        {"folder": folder_a, "succeeded": True, "account_id": "123456789012"},
        {"folder": folder_b, "succeeded": True, "account_id": "123456789012"},
    ]
    steps = [[folder_a], [folder_b]]
    body = pipeline_plan_preview_comment(
        outcomes,
        artifacts,
        action="plan",
        steps=steps,
    )
    assert body.startswith("## Pipeline plan: 4 to add\n\n**2 folders, in apply order**\n\n| Step | Folder | Result |")
    assert "Security:" not in body
    assert "Cost:" not in body
    assert body.index(folder_a) < body.index(folder_b)
    assert f"| 1/2 | `{folder_a}` | 📝 3 to add |" in body
    assert f"| 2/2 | `{folder_b}` | 📝 1 to add |" in body
    assert "<summary>Scope of this preview</summary>" in body
    assert "This preview shows only plans" in body
    assert body.count("<details>") == body.count("</details>")


def test_failed_folder_without_plan_has_no_result():
    body = pipeline_plan_preview_comment(
        [{"folder": "db", "account_id": "123456789012", "succeeded": False, "status": "failed"}],
        {"db": {"validate.out": "invalid input"}},
        steps=[["db"]],
    )
    assert body.startswith("## Pipeline plan: 1 folder without a result\n")
    assert "| 1/1 | `db` | ❌ failed |" in body
    assert "a folder without a result is not clean" not in body
    assert "**Next:**" not in body
    assert "no changes" not in body.lower()
    assert "no resource changes" not in body.lower()
    assert "0 to add" not in body


def test_destroy_pipeline_plan_preview_reverses_step_order():
    folder_a = "terraform/primary/ap-northeast-1/05-s3-bucket"
    folder_b = "terraform/primary/ap-northeast-1/04-cloudwatch-log-group"
    artifacts = {
        folder_a: {
            "destroy.plan.out": "Plan: 0 to add, 0 to change, 3 to destroy\n- resource aws_s3_bucket.this",
        },
        folder_b: {
            "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy\n- resource aws_cloudwatch_log_group.this",
        },
    }
    outcomes = [
        {"folder": folder_a, "succeeded": True, "account_id": "123456789012"},
        {"folder": folder_b, "succeeded": True, "account_id": "123456789012"},
    ]
    steps = [[folder_b], [folder_a]]
    body = pipeline_plan_preview_comment(
        outcomes,
        artifacts,
        action="plan_destroy",
        steps=steps,
    )
    assert body.startswith("## ⚠️ Pipeline destroy plan: 4 to destroy, replacements included\n")
    assert "**2 folders, in destroy order**" in body
    assert body.index(folder_b) < body.index(folder_a)
    assert f"| 2/2 | `{folder_a}` | ⚠️ 3 to destroy, replacements included |" in body


@pytest.mark.parametrize(("action", "steps", "expected"), [
    ("plan", [["a"], ["b", "c"]], [("a", "1/2"), ("b", "2/2"), ("c", "2/2")]),
    ("plan_destroy", [["b", "c"], ["a"]], [("b", "1/2"), ("c", "1/2"), ("a", "2/2")]),
])
def test_preview_numbers_parallel_folders_like_the_registry(action, steps, expected):
    outcomes = [{"folder": name, "account_id": "123456789012", "succeeded": True} for name in "abc"]
    body = pipeline_plan_preview_comment(outcomes, {}, action=action, steps=steps)

    assert re.findall(r"^\| (\d+/\d+) \| `(\w)` \|", body, re.M) == [(step, name) for name, step in expected]
    with_plans = pipeline_plan_preview_comment(
        outcomes,
        {name: {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.",
                "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy."} for name in "abc"},
        action=action,
        steps=steps,
    )
    assert re.findall(r"<summary>Step (\d+/\d+) · <code>(\w)</code>", with_plans) == [(step, name) for name, step in expected]
    recorded = _folder_step_indexes(steps)
    assert [(name, f"{registry_step_index_from_state(recorded[name])}/{len(steps)}") for name, _ in expected] == expected
    assert "Folders with the same step form one parallel group" in body


def test_group_note_matches_the_order_mutations_use(tmp_path):
    path = tmp_path / ".openci_tf/pipelines/core.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("steps:\n  - folder: a\n  - parallel:\n      - folder: b\n      - folder: c\n")
    for name in "abc":
        (tmp_path / name / ".openci_tf").mkdir(parents=True)
        (tmp_path / name / ".openci_tf/config.yaml").write_text("account_alias: production\n")
    pipeline = load_pipeline(tmp_path, "core")

    def rows_and_body(action):
        steps = _pipeline_steps(pipeline.steps, action=action)
        body = pipeline_plan_preview_comment([], {}, action=action, steps=steps)
        return re.findall(r"^\| \d+/\d+ \| `(\w)` \|", body, re.M), body

    rows, body = rows_and_body("plan")
    assert rows == list(flatten_pipeline_folders(pipeline)) == ["a", "b", "c"]
    assert "Apply takes one folder at a time in the order listed" in body
    rows, body = rows_and_body("plan_destroy")
    assert rows == ["b", "c", "a"]
    assert list(flatten_pipeline_folders(pipeline, reverse=True)) == ["c", "b", "a"]
    assert "starts with the last folder listed in each group" in body
    assert "does not follow the rows below" in body


def test_preview_without_a_parallel_group_has_no_group_note():
    body = pipeline_plan_preview_comment([], {}, steps=[["a"], ["b"]])
    assert "parallel group" not in body


def test_render_pipeline_plan_focus_posts_single_preview_comment(monkeypatch):
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setattr(render_handler, "get_github_token", lambda _: "token")
    monkeypatch.setattr(
        render_handler.boto3,
        "resource",
        lambda *_: SimpleNamespace(Table=lambda _: object()),
    )
    monkeypatch.setattr(
        render_handler,
        "list_text_prefix",
        lambda *_args, **_kw: {
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy\n+ resource aws_s3_bucket.this",
        },
    )
    monkeypatch.setattr(render_handler, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render_handler.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render_handler, "_delete_generated_comment", lambda *_, **__: None)
    monkeypatch.setattr(render_handler, "_retire_answered_skip_notices", lambda *_a, **_k: None)
    monkeypatch.setattr(render_handler, "_delete_transient_status_comment", lambda *_args: [])
    monkeypatch.setattr(
        render_handler,
        "delete_acknowledged_command_comment",
        lambda *_, **__: [],
    )
    posted: list[tuple[str, str]] = []

    def capture(_client, _repo, _pr, body, action, folder, **kwargs):
        posted.append((folder, body))
        return 1

    monkeypatch.setattr(render_handler, "_delete_and_repost", capture)

    render_handler.handler(
        {
            "action": "plan",
            "pipeline_plan_focus": True,
            "run_id": "1788002454579.7e34ddd6",
            "steps": [["terraform/primary/ap-northeast-1/05-s3-bucket"]],
            "webhook_info": {
                "repo_name": "org/repo",
                "pr_number": 7,
                "commit_hash": "a" * 40,
                "comment_id": 42,
                "comment_body": "tf plan pipeline data/primary",
                "pipeline": "data/primary",
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "outcomes": [
                {
                    "folder": "terraform/primary/ap-northeast-1/05-s3-bucket",
                    "account_id": "123456789012",
                    "execution_id": "inner.plan.0",
                    "succeeded": True,
                }
            ],
            "skipped": [],
        },
        None,
    )

    folder_posts = [folder for folder, _ in posted if folder != "all"]
    assert folder_posts == []
    summary_body = next(body for folder, body in posted if folder == "all")
    assert summary_body.startswith("## Pipeline plan `data/primary`: 1 to add\n")
    assert "tfsec" not in summary_body
    assert "`tf apply pipeline" not in summary_body
    assert "**Next:**" not in summary_body
    assert "Each folder then needs its own confirmation" not in summary_body
    assert summary_body.count("## ") == 1
    assert "**Command:** `tf plan pipeline data/primary`" in summary_body
    assert "This preview shows only plans" in summary_body
