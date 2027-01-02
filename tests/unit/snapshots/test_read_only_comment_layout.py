# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stable layout checks for summary tables and collapsed folder comments."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.domain.formatters.artifacts import (
    folder_comment,
    mutation_terminal_comment,
    pipeline_failure_comment,
    pipeline_plan_preview_comment,
    summary,
)

_SETUP = {
    "init.out": "Terraform has been successfully initialized!",
    "validate.out": "Success! The configuration is valid.",
}


def test_plan_summary_table_order():
    body = summary(
        [
            {"folder": "infra/z", "account_id": "123456789012", "succeeded": True},
            {"folder": "infra/a", "account_id": "123456789012", "status": "failed"},
        ],
        {
            "infra/z": {
                **_SETUP,
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            },
            "infra/a": _SETUP,
        },
        action="plan",
    )
    assert body.split("| Folder | Setup | Plan |")[1].index("`infra/a`") < body.index("`infra/z`")


def test_folder_comment_child_order():
    body = folder_comment(
        "infra/x",
        {"status": "succeeded", "account_id": "123456789012", "succeeded": True},
        {
            **_SETUP,
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
        action="plan",
    )
    setup = body.index("<summary>Setup")
    plan = body.index("<summary>Plan")
    security = body.index("<summary>Security")
    assert setup < plan < security


def _markdown_table_chunk(body: str, marker: str) -> str:
    start = body.index(marker)
    lines: list[str] = []
    for line in body[start:].splitlines():
        if line.startswith("|"):
            lines.append(line)
        elif lines:
            break
    return "\n".join(lines)


def _assert_contiguous_markdown_table(body: str, marker: str) -> None:
    chunk = _markdown_table_chunk(body, marker)
    assert len(chunk.splitlines()) >= 3
    assert "\n\n" not in chunk


def _production_route_samples(account: str) -> dict[str, str]:
    artifacts = {
        **_SETUP,
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
        "tfsec.json": '{"results":[]}',
        "infracost.json": '{"totalMonthlyCost":"0"}',
    }
    plan_art = {
        **_SETUP,
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
        "tfsec.json": '{"results":[]}',
        "infracost.json": '{"totalMonthlyCost":"0"}',
    }
    destroy_art = {
        **_SETUP,
        "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy",
    }
    return {
        "plan-single.md": summary(
            [{"folder": "infra/sample", "account_id": account, "succeeded": True}],
            {"infra/sample": artifacts},
            action="plan",
        ),
        "drift-single.md": summary(
            [{"folder": "infra/sample", "account_id": account, "succeeded": True, "drift_detected": True}],
            {"infra/sample": {**_SETUP, "tf/plan.out": "Plan: 0 to add, 1 to change, 0 to destroy"}},
            action="drift",
        ),
        "plan-multi.md": summary(
            [
                {"folder": "infra/a", "account_id": account, "succeeded": True},
                {"folder": "infra/b", "account_id": account, "succeeded": True},
            ],
            {"infra/a": artifacts, "infra/b": {**artifacts, "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"}},
            action="plan",
        ),
        "apply-stopped.md": pipeline_failure_comment(
            action="apply",
            failed_step="RunFoldersSequential",
            failure_label="RunFoldersSequential",
            folders=["infra/sample"],
            rows=[
                {
                    "folder": "infra/sample",
                    "account_id": account,
                    "status": "failed",
                    "outcome": {"error": "sample provider error"},
                    "failure_details": {"stage": "apply", "summary": "sample failure"},
                }
            ],
            reason=None,
            console_url=None,
        ),
        "apply-terminal.md": mutation_terminal_comment(
            action="apply",
            folder="infra/sample",
            account_id=account,
            commit_hash="a" * 40,
            succeeded=False,
            pinned_plan_artifact="tf/plan.tfplan",
            console_url=None,
            codebuild_url=None,
            codebuild_account_id=None,
            plan_show_text="Plan: 1 to add, 0 to change, 0 to destroy.",
            plan_show_pointer=None,
            error="sample provider error",
            failure_details={"stage": "apply", "summary": "sample failure"},
        ),
        "pipeline-plan-preview.md": pipeline_plan_preview_comment(
            [
                {"folder": "infra/a", "succeeded": True, "account_id": account},
                {"folder": "infra/b", "succeeded": True, "account_id": account},
            ],
            {"infra/a": plan_art, "infra/b": {**plan_art, "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"}},
            action="plan",
            steps=[["infra/a"], ["infra/b"]],
            pipeline="core",
            last_step=1,
        ),
        "pipeline-destroy-preview.md": pipeline_plan_preview_comment(
            [
                {"folder": "infra/a", "succeeded": True, "account_id": account},
                {"folder": "infra/b", "succeeded": True, "account_id": account},
            ],
            {
                "infra/a": {**destroy_art, "destroy.plan.out": "Plan: 0 to add, 0 to change, 2 to destroy"},
                "infra/b": destroy_art,
            },
            action="plan_destroy",
            steps=[["infra/b"], ["infra/a"]],
            pipeline="core",
            last_step=0,
        ),
    }


def test_production_route_samples_keep_tables_contiguous_and_match_collapsed_rows():
    account = "123456789012"
    samples = _production_route_samples(account)
    for name, body in samples.items():
        visible = body.split("<details>", 1)[0]
        if "| Folder | Setup |" in visible:
            _assert_contiguous_markdown_table(visible, "| Folder | Setup |")
        if "| Folder | Approved plan |" in visible:
            _assert_contiguous_markdown_table(visible, "| Folder | Approved plan |")
    plan = samples["plan-single.md"]
    assert "| `infra/sample` | ✅ | ✅ +1 ~0 -0 | ✅ none | ✅ $0/mo |" in plan
    assert "Security: no findings" in plan
    assert "<summary>Security ✅</summary>" in plan
    drift = samples["drift-single.md"]
    assert "<summary>Security —</summary>" in drift
    assert "<summary>Security ❔</summary>" not in drift
    stopped = samples["apply-stopped.md"]
    assert "openci-tf run failed at RunFoldersSequential." in stopped
    assert "`sample failure`" in stopped
    _assert_contiguous_markdown_table(stopped.split("<details>", 1)[0], "| Folder | Approved plan |")


def test_valid_empty_tfsec_json_without_pretty_output_reads_as_clean():
    body = summary(
        [{"folder": "infra/x", "account_id": "123456789012", "succeeded": True}],
        {
            "infra/x": {
                **_SETUP,
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="plan",
    )
    assert "| `infra/x` | ✅ | ✅ +0 ~0 -0 | ✅ none | ✅ $0/mo |" in body
    assert "Security: no findings" in body
    malformed = summary(
        [{"folder": "infra/x", "account_id": "123456789012", "succeeded": True}],
        {
            "infra/x": {
                **_SETUP,
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": "not-json",
            }
        },
        action="plan",
    )
    assert "| ✅ +0 ~0 -0 | ❔ |" in malformed


def test_compact_single_folder_plan_matches_summary_table_row():
    artifacts = {
        **_SETUP,
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
        "tfsec.json": '{"results":[]}',
        "infracost.json": '{"totalMonthlyCost":"0"}',
    }
    outcome = {"folder": "infra/x", "account_id": "123456789012", "succeeded": True}
    listed = summary([outcome], {"infra/x": artifacts}, action="plan")
    delivered = folder_comment(
        "infra/x",
        outcome,
        artifacts,
        action="plan",
        include_compact_summary=True,
    )
    table_line = next(line for line in listed.splitlines() if "`infra/x`" in line and line.startswith("|"))
    assert table_line in delivered
    assert delivered.index("## Plan of 1 folder:") < delivered.index("<details>")


def test_summary_and_folder_comments_balance_details_tags():
    plan_body = summary(
        [{"folder": "infra/x", "account_id": "123456789012", "succeeded": True}],
        {
            "infra/x": {
                **_SETUP,
                "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"1.00"}',
            }
        },
        action="plan",
    )
    drift_body = summary(
        [{"folder": "infra/x", "account_id": "123456789012", "succeeded": True, "drift_detected": True}],
        {"infra/x": {**_SETUP, "tf/plan.out": "Plan: 0 to add, 1 to change, 0 to destroy"}},
        action="drift",
    )
    for body in (plan_body, drift_body):
        assert "| Folder |" in body
        assert body.lower().count("<details>") == body.lower().count("</details>")


@pytest.mark.skipif(not os.environ.get("OPENCI_TF_LAYOUT_SAMPLES"), reason="sample export disabled")
def test_write_presentation_sample_markdown() -> None:
    """Write synthetic rendered bodies for manual review. Enable with OPENCI_TF_LAYOUT_SAMPLES=<dir>."""
    root = Path(os.environ["OPENCI_TF_LAYOUT_SAMPLES"])
    root.mkdir(parents=True, exist_ok=True)
    account = "123456789012"
    artifacts = {
        **_SETUP,
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
        "tfsec.json": '{"results":[]}',
        "infracost.json": '{"totalMonthlyCost":"0"}',
    }
    samples = _production_route_samples(account)
    for name, text in samples.items():
        path = root / name
        path.write_text(text, encoding="utf-8")
        assert path.stat().st_size > 0