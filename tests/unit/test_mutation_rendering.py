# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Terminal apply/destroy PR comment rendering requirements."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from src.domain.formatters.artifacts import mutation_terminal_comment, summary
from src.platform.github.client import comment_url
from src.services.render import handler as render


def _mutation_terminal_body(
    *,
    action: str = "apply",
    plan_show_text: str | None = "Plan: 1 to add, 0 to change, 0 to destroy",
    plan_show_pointer: str | None = None,
) -> str:
    return mutation_terminal_comment(
        action=action,
        folder="terraform/eu-west-1/02-ec2",
        account_id="REPLACE_MAIN_ACCOUNT",
        commit_hash="a" * 40,
        succeeded=True,
        pinned_plan_artifact="plan.tfplan" if action == "apply" else "destroy.plan.tfplan",
        console_url="https://example.test/states",
        codebuild_url="https://example.test/codebuild",
        codebuild_account_id="REPLACE_MAIN_ACCOUNT",
        plan_show_text=plan_show_text,
        plan_show_pointer=plan_show_pointer,
    )


def _assert_plan_in_collapsed_details(body: str) -> None:
    assert "<details>" in body
    assert "> <summary>Plan</summary>" in body
    assert "<summary>Pinned plan (tofu show)</summary>" not in body
    assert body.index("<details>") < body.index("```")


_PLAN_TRUNCATION_NOTE = "Output truncated. See S3 artifacts for full plan output."


def _assert_plan_truncation_note_outside_fence(body: str) -> None:
    assert body.count(_PLAN_TRUNCATION_NOTE) == 1
    before_note, _, _after_note = body.partition(_PLAN_TRUNCATION_NOTE)
    plan_start = before_note.index("> <summary>Plan</summary>")
    plan_section = before_note[plan_start:]
    fence_start = plan_section.index("```diff")
    fence_end = plan_section.index("```", fence_start + len("```diff"))
    fenced_body = plan_section[fence_start : fence_end + 3]
    assert _PLAN_TRUNCATION_NOTE not in fenced_body
    after_fence = plan_section[fence_end + 3 :]
    assert re.fullmatch(r"[\s>]*", after_fence), after_fence


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_terminal_mutation_success_includes_plan_in_collapsed_details(action):
    body = _mutation_terminal_body(action=action)
    _assert_plan_in_collapsed_details(body)


def test_terminal_mutation_does_not_inline_apply_or_destroy_logs():
    body = _mutation_terminal_body(
        plan_show_text="Terraform will perform the following actions:\n  # aws_instance.tracer",
    )
    assert "apply.out" not in body
    assert "destroy.out" not in body
    assert "```" in body


def test_mutation_plan_over_budget_truncates_with_note_outside_fence():
    plan_body = (
        "Plan: 1 to add, 0 to change, 0 to destroy\n"
        + ("+ resource aws_instance.probe\n" * 5_000)
    )
    assert len(plan_body) > 8_000
    body = _mutation_terminal_body(plan_show_text=plan_body)
    _assert_plan_truncation_note_outside_fence(body)


def test_summary_does_not_render_icon_legend():
    rendered = summary(
        [{"folder": "infra/a", "succeeded": True, "account_id": "123456789012"}],
        {
            "infra/a": {
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
    )
    assert "Legend" not in rendered
    assert "Drift:" not in rendered
    assert "Security:" not in rendered


def _stub_render_mutation_dependencies(monkeypatch):
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: object()))
    monkeypatch.setattr(render, "list_text_prefix", lambda *_args, **_kw: {
            "plan-show.out": "Plan: 0 to add, 0 to change, 1 to destroy",
            "apply.out": "Apply complete! Resources: 1 added.",
            "destroy.out": "Destroy complete! Resources: 1 destroyed.",
        },
    )
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_delete_generated_comment", lambda *_, **__: None)
    monkeypatch.setattr(render, "_delete_transient_status_comment", lambda *_, **__: [])
    monkeypatch.setattr(render, "_delete_pipeline_plan_preview_placeholder", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(render, "_cleanup_terminal_mutation_comments", lambda *_, **__: [])


def test_render_mutation_terminal_comment_is_markerless(monkeypatch):
    _stub_render_mutation_dependencies(monkeypatch)
    comments: list[str] = []

    def capture(_client, _repo, _pr, body, action, folder, **kwargs):
        if action == "apply":
            comments.append(body)
        return 1

    monkeypatch.setattr(render, "_delete_and_repost", capture)

    render.handler(
        {
            "action": "apply",
            "run_id": "1787000000000.abc12345",
            "webhook_info": {
                "repo_name": "<REPO_ORG>/<REPO_NAME>",
                "pr_number": 22,
                "commit_hash": "a" * 40,
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "outcomes": [
                {
                    "folder": "terraform/eu-west-1/02-ec2",
                    "account_id": "REPLACE_MAIN_ACCOUNT",
                    "execution_id": "inner.apply.0",
                    "succeeded": True,
                }
            ],
            "skipped": [],
        },
        None,
    )

    assert len(comments) == 1
    body = comments[0]
    assert "#openci-tf:::" not in body
    assert "## openci-tf command" in body
    _assert_plan_in_collapsed_details(body)
    assert "Apply complete!" not in body
    assert "Destroy complete!" not in body


@pytest.mark.parametrize(
    ("action", "source_label", "source_run_id"),
    [
        ("apply", "source plan run id", "1787880280961.7e34ddd6"),
        ("destroy", "source destroy-plan run id", "1787884548233.c7ac9302"),
    ],
)
def test_render_mutation_terminal_comment_includes_source_plan_run_id(
    monkeypatch, action, source_label, source_run_id
):
    _stub_render_mutation_dependencies(monkeypatch)
    monkeypatch.setattr(
        render,
        "get_bounded_json",
        lambda *_args, **_kwargs: {"source_plan_run_id": source_run_id},
    )
    comments: list[str] = []

    def capture(_client, _repo, _pr, body, captured_action, folder, **kwargs):
        if captured_action == action and folder == "terraform/eu-west-1/02-ec2":
            comments.append(body)
        return 1

    monkeypatch.setattr(render, "_delete_and_repost", capture)

    render.handler(
        {
            "action": action,
            "run_id": "1787000000000.abc12345",
            "webhook_info": {
                "repo_name": "<REPO_ORG>/<REPO_NAME>",
                "pr_number": 22,
                "comment_id": 102,
                "comment_body": f"tf {action} confirm deadbee",
                "commit_hash": "a" * 40,
            },
            "requested_comment_id": 101,
            "requested_comment_body": f"tf {action} terraform/eu-west-1/02-ec2",
            "intent_comment_id": 103,
            "consumed_confirm_token": "deadbee",
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "outcomes": [
                {
                    "folder": "terraform/eu-west-1/02-ec2",
                    "account_id": "REPLACE_MAIN_ACCOUNT",
                    "execution_id": "outer.child",
                    "output": {
                        "exec_id": "inner.mutation.0",
                        "succeeded": True,
                        "manifest_s3_uri": "s3://tmp/openci-tf/manifest.json",
                    },
                }
            ],
            "skipped": [],
        },
        None,
    )

    assert len(comments) == 1
    body = comments[0]
    assert f"- {source_label}: `{source_run_id}`" in body
    assert "deadbee" not in body
    assert f"tf {action} confirm <redacted>" in body
    assert "<summary>Metadata</summary>" in body


def _pipeline_render_event(
    *,
    step_index: int,
    step_count: int,
    action: str,
    confirm_token: str = "deadbee",
) -> dict:
    return {
        "action": action,
        "run_id": "1787000000000.abc12345",
        "webhook_info": {
            "repo_name": "<REPO_ORG>/<REPO_NAME>",
            "pr_number": 22,
            "commit_hash": "a" * 40,
            "comment_id": 102,
            "comment_body": f"tf {action} confirm {confirm_token}",
            "pipeline": "data/primary",
            "pipeline_step_index": step_index,
            "pipeline_step_count": step_count,
        },
        "requested_comment_id": 101,
        "requested_comment_body": f"tf {action} pipeline data/primary step {step_index}",
        "intent_comment_id": 103,
        "consumed_confirm_token": confirm_token,
        "settings": {"ssm_openci_tf_github_token": "/token"},
        "outcomes": [
            {
                "folder": "terraform/eu-west-1/02-ec2",
                "account_id": "REPLACE_MAIN_ACCOUNT",
                "execution_id": f"inner.{action}.0",
                "status": "succeeded",
                "succeeded": True,
            }
        ],
        "skipped": [],
    }


def _capture_pipeline_terminal_body(
    monkeypatch, *, step_index: int, step_count: int, action: str = "apply"
) -> str:
    _stub_render_mutation_dependencies(monkeypatch)
    comments: list[str] = []

    def capture(_client, _repo, _pr, body, action, folder, **kwargs):
        if folder == "all":
            comments.append(body)
        return 1

    monkeypatch.setattr(render, "_delete_and_repost", capture)
    monkeypatch.setattr("src.services.render.handler._upsert_managed_comment", capture)
    render.handler(
        _pipeline_render_event(action=action, step_index=step_index, step_count=step_count),
        None,
    )
    assert len(comments) == 1
    return comments[0]


def _assert_pipeline_body_order(body: str, *, note: str, action: str = "apply") -> None:
    assert "## openci-tf command" in body
    assert f"> **Pipeline {action} · checkpoint" in body
    note_pos = body.index(note)

    assert note_pos > 0
    assert "deadbee" not in body
    assert body.count(note) == 1


@pytest.mark.parametrize("action,flag", [("apply", ""), ("destroy", " --destroy")])
def test_render_pipeline_next_step_body_order(monkeypatch, action, flag):
    body = _capture_pipeline_terminal_body(
        monkeypatch, action=action, step_index=1, step_count=2
    )
    note = (
        f"> [!NOTE]\n> Replan with `tf plan{flag} pipeline data/primary`.\n"
        f"> After reviewing the result, post `tf {action} pipeline data/primary step 2`."
    )
    _assert_pipeline_body_order(body, action=action, note=note)
    _assert_plan_in_collapsed_details(body)


_ACCOUNT = "123456789012"
_FULL_SHA = "a" * 40
_REPO = "williaumwu/openci-test-gitops"
_PR = 10
_RUN_ID = "1788034054870.538c5fed"
_FOLDER_A = "terraform/primary/ap-northeast-1/05-s3-bucket"
_FOLDER_B = "terraform/primary/ap-northeast-1/04-cloudwatch-log-group"


def _mutation_outcome(folder: str, **overrides):
    base = {
        "folder": folder,
        "account_id": _ACCOUNT,
        "execution_id": f"inner.destroy.{folder[-2:]}",
        "succeeded": True,
        "status": "succeeded",
    }
    base.update(overrides)
    return base


def _folder_urls(comment_ids: dict[str, int]) -> dict[str, str]:
    return {
        folder: comment_url(_REPO, _PR, comment_id)
        for folder, comment_id in comment_ids.items()
    }


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_mutation_summary_two_folder_success_golden(action):
    comment_ids = {_FOLDER_A: 101, _FOLDER_B: 102}
    rendered = summary(
        [
            _mutation_outcome(_FOLDER_A),
            _mutation_outcome(_FOLDER_B),
        ],
        action=action,
        folder_urls=_folder_urls(comment_ids),
    )
    verb = "Apply" if action == "apply" else "Destroy"
    assert rendered == "\n".join(
        [
            f"## openci-tf {action}",
            "",
            f"**Type:** {verb}",
            "",
            "**2 folders** · **2 succeeded** · **0 failed**",
            "",
            "| Folder | Result |",
            "|--------|--------|",
            f"| [`{_FOLDER_B}`]({comment_url(_REPO, _PR, 102)}) | {verb} ✅ |",
            f"| [`{_FOLDER_A}`]({comment_url(_REPO, _PR, 101)}) | {verb} ✅ |",
        ]
    )


def test_mutation_summary_orders_attention_first_and_counts_honestly():
    comment_ids = {
        "folder/succeeded": 1,
        "folder/failed": 2,
        "folder/skipped": 3,
        "folder/unknown": 4,
    }
    rendered = summary(
        [
            _mutation_outcome("folder/succeeded"),
            _mutation_outcome(
                "folder/failed", succeeded=False, status="failed", error="boom"
            ),
            _mutation_outcome("folder/skipped", status="skipped", succeeded=None),
            _mutation_outcome("folder/unknown", status="unknown", succeeded=None),
        ],
        action="destroy",
        folder_urls=_folder_urls(comment_ids),
    )
    assert "**4 folders** · **1 succeeded** · **1 failed** · **1 skipped** · **1 other**" in rendered
    rows = [
        line
        for line in rendered.splitlines()
        if line.startswith("| [`folder/")
    ]
    assert [row.split("`", 2)[1] for row in rows] == [
        "folder/failed",
        "folder/unknown",
        "folder/skipped",
        "folder/succeeded",
    ]
    assert "| Destroy ❌ |" in rendered
    assert "| Destroy ❔ |" in rendered
    assert "| Destroy ⏭️ |" in rendered
    assert "| Destroy ✅ |" in rendered


def test_mutation_summary_escapes_markdown_and_omits_account_columns():
    folder = "infra/|pipe|`tick`"
    rendered = summary(
        [_mutation_outcome(folder)],
        action="apply",
        folder_urls={folder: "https://example.test/comment"},
    )
    assert "| Folder | Result |" in rendered
    assert "| Account |" not in rendered
    assert "CodeBuild" not in rendered
    assert "commit:" not in rendered
    assert "[`infra/\\|pipe\\|tick`](https://example.test/comment)" in rendered


def _stub_multi_folder_destroy_render(monkeypatch):
    _stub_render_mutation_dependencies(monkeypatch)
    monkeypatch.setattr(
        render,
        "get_bounded_json",
        lambda *_args, **_kwargs: {"source_plan_run_id": "1788032204312.538c5fed"},
    )
    cleanup_calls: list[tuple] = []
    registry_calls: list[tuple] = []

    monkeypatch.setattr(
        render,
        "_cleanup_terminal_mutation_comments",
        lambda *args, **kwargs: cleanup_calls.append((args, kwargs)) or [],
    )
    monkeypatch.setattr(
        render,
        "_update_run_registry",
        lambda *args, **kwargs: registry_calls.append((args, kwargs)),
    )
    return cleanup_calls, registry_calls


def test_render_multi_folder_destroy_posts_summary_and_succeeds(monkeypatch):
    """Reproduce multi-folder destroy: folder comments, summary, cleanup, succeeded."""
    cleanup_calls, registry_calls = _stub_multi_folder_destroy_render(monkeypatch)
    posted: dict[str, str] = {}
    comment_ids = {_FOLDER_A: 201, _FOLDER_B: 202}

    def capture(_client, _repo, _pr, body, action, folder, **kwargs):
        if folder == "all":
            posted["summary"] = body
            return 999
        posted[f"folder:{folder}"] = body
        return comment_ids[folder]

    monkeypatch.setattr(render, "_delete_and_repost", capture)

    result = render.handler(
        {
            "action": "destroy",
            "run_id": _RUN_ID,
            "webhook_info": {
                "repo_name": _REPO,
                "pr_number": _PR,
                "comment_id": 300,
                "comment_body": "tf destroy confirm deadbee",
                "commit_hash": _FULL_SHA,
            },
            "requested_comment_id": 299,
            "requested_comment_body": (
                f"tf destroy {_FOLDER_A},{_FOLDER_B}"
            ),
            "intent_comment_id": 301,
            "consumed_confirm_token": "deadbee",
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "outcomes": [
                _mutation_outcome(_FOLDER_A),
                _mutation_outcome(_FOLDER_B),
            ],
            "skipped": [],
        },
        None,
    )

    assert result["execution_failed"] is False
    assert result["rendered"] is True
    assert f"folder:{_FOLDER_A}" in posted
    assert f"folder:{_FOLDER_B}" in posted
    summary_body = posted["summary"]
    assert "## openci-tf destroy" in summary_body
    assert "**Type:** Destroy" in summary_body
    assert "**2 folders** · **2 succeeded** · **0 failed**" in summary_body
    assert (
        f"| [`{_FOLDER_A}`]({comment_url(_REPO, _PR, 201)}) | Destroy ✅ |"
        in summary_body
    )
    assert (
        f"| [`{_FOLDER_B}`]({comment_url(_REPO, _PR, 202)}) | Destroy ✅ |"
        in summary_body
    )
    assert "## openci-tf command" in summary_body
    assert "<summary>Metadata</summary>" in summary_body
    assert summary_body.rstrip().endswith("</details>")
    assert "deadbee" not in summary_body
    assert "confirm <redacted>" in summary_body
    assert summary_body.count("<summary>Metadata</summary>") == 1
    assert "CodeBuild" not in summary_body
    assert cleanup_calls
    assert registry_calls


def test_render_pipeline_apply_completion_body_order(monkeypatch):
    body = _capture_pipeline_terminal_body(
        monkeypatch, step_index=2, step_count=2
    )
    note = "> [!NOTE]\n> Pipeline `data/primary` complete (2 folders applied)."
    _assert_pipeline_body_order(body, note=note)
    _assert_plan_in_collapsed_details(body)
