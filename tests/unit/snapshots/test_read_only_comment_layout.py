# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stable layout checks for summary tables and collapsed folder comments."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from src.domain.formatters.artifacts import folder_comment, mutation_terminal_comment, pipeline_failure_comment, summary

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
    samples = {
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
    }
    for name, text in samples.items():
        path = root / name
        path.write_text(text, encoding="utf-8")
        assert path.stat().st_size > 0