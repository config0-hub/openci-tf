# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Terminal apply/destroy PR comment rendering requirements."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.domain.formatters.artifacts import mutation_terminal_comment, summary
from src.platform.github.client import comment_url
from src.services.render import handler as render
from tests.helpers.comment_client import CommentClient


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
    assert "<summary>Approved plan</summary>" in body
    assert body.index("<details>") < body.index("```")


_PLAN_TRUNCATION_NOTE = "> Plan output is cut to fit a GitHub comment."


def _assert_plan_truncation_note_outside_fence(body: str) -> None:
    assert body.count(_PLAN_TRUNCATION_NOTE) == 1
    before_note, _, _after_note = body.partition(_PLAN_TRUNCATION_NOTE)
    plan_start = before_note.index("<summary>Approved plan</summary>")
    plan_section = before_note[plan_start:]
    fence_start = plan_section.index("```diff")
    fence_end = plan_section.index("```", fence_start + len("```diff"))
    fenced_body = plan_section[fence_start : fence_end + 3]
    assert _PLAN_TRUNCATION_NOTE not in fenced_body
    after_fence = plan_section[fence_end + 3 :]
    assert not after_fence.strip(), after_fence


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


def test_clean_summary_is_one_line_and_one_disclosure():
    rendered = summary(
        [{"folder": "infra/a", "succeeded": True, "account_id": "123456789012"}],
        {
            "infra/a": {
                "init.out": "Terraform has been successfully initialized!",
                "validate.out": "Success! The configuration is valid.",
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
    )
    prefix = "\n".join(
        [
            "## Plan of 1 folder: 1 unchanged",
            "",
            "| Folder | Setup | Plan | Security | Cost |",
            "|--------|-------|------|----------|------|",
            "| `infra/a` | ✅ | ✅ no changes | ✅ none | ✅ $0/mo |",
        ]
    )
    assert rendered.startswith(prefix)
    assert rendered.endswith("</details>")
    assert rendered.count("<details>") == rendered.count("</details>")


def _stub_render_mutation_dependencies(monkeypatch) -> CommentClient:
    client = CommentClient()
    monkeypatch.setattr(render, "GitHubClient", lambda _: client)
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
    return client


def test_render_mutation_terminal_comment_names_only_its_own_run(monkeypatch):
    comments = _stub_render_mutation_dependencies(monkeypatch).posted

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
    # No later run finds and replaces this history by folder.
    assert "#openci-tf:::" not in body and "comment_object_id" not in body
    assert body.endswith("\n\n<!-- openci-tf:mutation-run run:1787000000000.abc12345 state:result -->")
    assert body.startswith("## Apply succeeded ✅\n")
    assert "| `terraform/eu-west-1/02-ec2` |" in body
    assert "**Requested command:** `tf apply`" in body
    _assert_plan_in_collapsed_details(body)
    assert "Apply complete!" not in body
    assert "Destroy complete!" not in body


@pytest.mark.parametrize(
    ("action", "source_label", "source_run_id"),
    [
        ("apply", "Source plan run ID", "1787880280961.7e34ddd6"),
        ("destroy", "Source destroy plan run ID", "1787884548233.c7ac9302"),
    ],
)
def test_render_mutation_terminal_comment_includes_source_plan_run_id(
    monkeypatch, action, source_label, source_run_id
):
    comments = _stub_render_mutation_dependencies(monkeypatch).posted
    monkeypatch.setattr(
        render,
        "_verified_manifest",
        lambda *_args, **_kwargs: {"source_plan_run_id": source_run_id},
    )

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
    assert body.count("<summary>Run details and files</summary>") == 1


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
    comments = _stub_render_mutation_dependencies(monkeypatch).posted
    render.handler(
        _pipeline_render_event(action=action, step_index=step_index, step_count=step_count),
        None,
    )
    assert len(comments) == 1
    return comments[0]


def _assert_pipeline_body_order(body: str, *, note: str, action: str = "apply") -> None:
    assert body.startswith(f"## Pipeline {action} `data/primary`: last recorded result is step ")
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
    assert " · approved plan</summary>\n\n```diff\n" in body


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
    col = "Apply" if action == "apply" else "Destroy"
    noun = "Apply" if action == "apply" else "Destroy"
    sep = "|--------|---------------|" + "-" * (len(col) + 2) + "|"
    assert rendered == "\n".join(
        [
            f"## {noun} of 2 folders: 2 succeeded",
            "",
            f"| Folder | Approved plan | {col} |",
            sep,
            f"| [`{_FOLDER_B}`]({comment_url(_REPO, _PR, 102)}) | ❔ | ✅ totals not recorded |",
            f"| [`{_FOLDER_A}`]({comment_url(_REPO, _PR, 101)}) | ❔ | ✅ totals not recorded |",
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
    assert rendered.startswith("## Destroy of 4 folders: 1 failed, 1 result unknown, 1 not run, 1 succeeded")
    rows = [line for line in rendered.splitlines() if line.startswith("| [`folder/")]
    assert [row.split("`", 2)[1] for row in rows] == [
        "folder/failed",
        "folder/unknown",
        "folder/skipped",
        "folder/succeeded",
    ]
    assert "❌ what changed is unknown" in rows[0]


def test_mutation_summary_escapes_markdown_and_omits_account_columns():
    folder = "infra/|pipe|`tick`"
    rendered = summary(
        [_mutation_outcome(folder)],
        action="apply",
        folder_urls={folder: "https://example.test/comment"},
    )
    assert "CodeBuild" not in rendered
    assert "commit:" not in rendered
    assert "| [`infra/\\|pipe\\|tick`](https://example.test/comment) | ❔ | ✅ totals not recorded |" in rendered


def _stub_multi_folder_destroy_render(monkeypatch):
    client = _stub_render_mutation_dependencies(monkeypatch)
    monkeypatch.setattr(
        render,
        "_verified_manifest",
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
    return client, cleanup_calls, registry_calls


def test_render_multi_folder_destroy_posts_one_comment_and_succeeds(monkeypatch):
    """Reproduce multi-folder destroy: one comment with every folder, cleanup, succeeded."""
    client, cleanup_calls, registry_calls = _stub_multi_folder_destroy_render(monkeypatch)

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
    [summary_body] = client.posted
    assert summary_body.startswith("## Destroy of 2 folders: 2 succeeded")
    assert "| Folder | Approved plan | Destroy |" in summary_body
    for folder in (_FOLDER_A, _FOLDER_B):
        assert f"`{folder}`" in summary_body
        assert f"**Folder `{folder}`**" in summary_body
    assert "deadbee" not in summary_body
    assert "confirm <redacted>" in summary_body
    assert summary_body.count("<summary>Run details and files</summary>") == 1
    assert cleanup_calls
    assert registry_calls


def test_render_pipeline_apply_completion_body_order(monkeypatch):
    body = _capture_pipeline_terminal_body(
        monkeypatch, step_index=2, step_count=2
    )
    note = "> [!NOTE]\n> Every step of pipeline `data/primary` has a confirmed success (2 folders applied)."
    _assert_pipeline_body_order(body, note=note)
    assert " · approved plan</summary>\n\n```diff\n" in body
