# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Golden tests for the artifact-driven Phase-2 PR formatter contract."""
from pathlib import Path

import pytest

from src.domain.formatters.artifacts import (
    closed_pr_rejection_comment,
    command_context_block,
    folder_comment,
    summary,
)

FIXTURES = Path("tests/fixtures/artifacts")
_FIXTURE_FILES = {
    "init.out": "init.txt",
    "validate.out": "validate.txt",
    "tf/plan.out": "plan.txt",
    "tfsec.json": "tfsec.json",
    "infracost.json": "infracost.json",
}


def _fixture_text(name: str) -> str:
    return (FIXTURES / _FIXTURE_FILES[name]).read_text()



def test_summary_plan_destroy_uses_destroy_output_and_security():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": {
                "destroy.plan.out": "Plan: 0 to add, 0 to change, 2 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="plan_destroy",
    )
    assert rendered.startswith("## Destroy plan of 1 folder: 1 with deletions or replacements")
    # Destroy plans run no cost check, so the entry claims no cost.
    assert "- ⚠️ `infra/vpc`: 2 to destroy, replacements included · Security: no findings\n" in rendered


def test_summary_plan_run_with_adds_only_shows_counts():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": {
                "tf/plan.out": "Plan: 3 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="plan",
    )
    assert rendered.startswith("## Plan of 1 folder: 1 with other changes")
    assert "- 📝 `infra/vpc`: 3 to add · Security: no findings · Cost: $0/mo" in rendered
    # New resources alone are ordinary. They raise no warning.
    assert "⚠️" not in rendered


def test_summary_plan_run_with_zero_delta_shows_no_changes():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": {
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="plan",
    )
    assert rendered.startswith("## Plan of 1 folder: 1 unchanged")
    assert "- ✅ `infra/vpc`: no resource changes · Security: no findings · Cost: $0/mo" in rendered


def test_summary_drift_run_names_the_drift_and_says_nothing_was_repaired():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account, "drift_detected": True}],
        {
            "infra/vpc": {
                "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="drift",
    )
    assert rendered.startswith("## Drift check of 1 folder: 1 with drift")
    assert "### Drift found\n\n- ⚠️ `infra/vpc`: drift found" in rendered
    assert "This check changed nothing, and openci-tf does not repair drift." in rendered


def test_summary_drift_run_clean_when_verified_false():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account, "drift_detected": False}],
        {
            "infra/vpc": {
                "tf/plan.out": "Plan: 3 to add, 0 to change, 0 to destroy",
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        },
        action="drift",
    )
    assert rendered.startswith("## Drift check of 1 folder: 1 without drift")
    assert "- ✅ `infra/vpc`: no drift" in rendered


@pytest.mark.parametrize(("result", "headline", "entry"), [
    ({"drift_detected": True}, "### ⚠️ Drift found in `infra/a`", "⚠️ `infra/a`: drift found"),
    ({"drift_detected": False}, "✅ **No drift in `infra/a`.**", "✅ `infra/a`: no drift"),
    ({}, "### ❔ Drift check result unknown for `infra/a`", "❔ `infra/a`: result unknown"),
    ({"drift_detected": 0}, "### ❔ Drift check result unknown for `infra/a`", "❔ `infra/a`: result unknown"),
    ({"drift_detected": "false"}, "### ❔ Drift check result unknown for `infra/a`", "❔ `infra/a`: result unknown"),
    ({"status": "unknown", "drift_detected": False}, "### ❔ Drift check result unknown for `infra/a`", "❔ `infra/a`: result unknown"),
    ({"status": "failed", "drift_detected": False}, "### ❌ Drift check failed for `infra/a`", "❌ `infra/a`: failed"),
    ({"credential_expired": True, "drift_detected": False}, "### ❌ Drift check failed for `infra/a`", "❌ `infra/a`: failed"),
    ({"succeeded": False, "drift_detected": True}, "### ❌ Drift check failed for `infra/a`", "❌ `infra/a`: failed"),
    ({"status": "infrastructure_error", "drift_detected": False}, "### ❌ Drift check failed for `infra/a`", "❌ `infra/a`: failed"),
])
def test_folder_and_pipeline_drift_use_collect_result_before_plan_text(result, headline, entry):
    folder = "infra/a"
    outcome = {"folder": folder, "account_id": "123456789012", "succeeded": True, **result}
    artifacts = {"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                 "drift.json": '{"drift":false}'}
    comment = folder_comment(folder, outcome, artifacts, action="drift")
    assert comment.startswith(headline)
    listed = summary([outcome], {folder: artifacts}, action="drift", steps=[[folder]])
    assert f"- {entry}" in listed
    assert ("✅" in listed) is entry.startswith("✅")


def test_drift_needs_no_text_and_report_still_uses_plan_counts():
    outcome = {"folder": "infra/a", "account_id": "123456789012",
               "succeeded": True, "drift_detected": True}
    assert "- ⚠️ `infra/a`: drift found" in summary([outcome], action="drift")
    artifacts = {"infra/a": {"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"}}
    assert "`infra/a`: no resource changes" in summary([outcome], artifacts, action="report")


def test_summary_table_uses_real_artifact_producer_shapes():
    account = "123456789012"
    rendered = summary([
        {"folder": "good", "account_id": account, "succeeded": True},
        {"folder": "drift", "account_id": account, "succeeded": True},
        {"folder": "failed", "account_id": account, "status": "failed"},
        {"folder": "broken", "account_id": account, "status": "infrastructure_error"},
    ], {
        "good": {
            "tf/plan.out": "not a plan",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
        "drift": {
            "tf/plan.out": "Plan: 0 to add, 1 to change, 0 to destroy",
            "tfsec.json": '{"results":[{"severity":"MEDIUM"}]}',
            "infracost.json": '{"totalMonthlyCost":"12.50"}',
        },
    }, action="plan")
    assert rendered.startswith("## Plan of 4 folders: 2 failed, 1 unknown, 1 with other changes")
    assert "- 📝 `drift`: 1 to change · Security: MEDIUM, 1 finding · Cost: $12.50/mo" in rendered
    # A failed folder never scanned, so its entry says nothing about security or cost.
    assert "- ❌ `broken`: failed\n" in rendered
    assert "- ❔ `good`: change totals unknown" in rendered
    assert [rendered.index(f"`{name}`") for name in ("broken", "failed", "good", "drift")] == sorted(
        rendered.index(f"`{name}`") for name in ("broken", "failed", "good", "drift")
    )


def test_folder_comment_for_plan_starts_with_the_outcome():
    artifacts = {name: _fixture_text(name) for name in ("init.out", "validate.out", "tf/plan.out", "tfsec.json", "infracost.json")}
    rendered = folder_comment("infra/good", {"status": "succeeded", "account_id": "123456789012"}, artifacts, action="plan")
    assert rendered.startswith("### Plan for `infra/good`: 1 to add, 1 to change\n")
    assert "Security: 🛑 HIGH, 2 findings · Cost: $12.50 (+$2.00)/mo" in rendered
    assert "comment `tf apply infra/good`. openci-tf then asks for a separate confirmation." in rendered


def test_folder_comment_redacts_confirm_token_in_artifact_output():
    rendered = folder_comment(
        "infra/good",
        {"status": "succeeded", "account_id": "123456789012"},
        {
            "init.out": "init ok",
            "validate.out": "Success! The configuration is valid.",
            "tf/plan.out": 'output message = "confirm abc123"',
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
        action="plan",
    )
    assert "confirm abc123" not in rendered
    assert "confirm <redacted>" in rendered


def test_folder_comment_redacts_confirm_token_in_terminal_error():
    rendered = folder_comment(
        "infra/good",
        {
            "status": "failed",
            "succeeded": False,
            "account_id": "123456789012",
            "error": "terraform failed after confirm abc123",
        },
        {},
        action="plan",
    )
    assert "confirm abc123" not in rendered
    assert "confirm <redacted>" in rendered


def test_folder_comment_plan_destroy_uses_destroy_output():
    rendered = folder_comment(
        "infra/good",
        {"status": "succeeded", "account_id": "123456789012"},
        {
            "init.out": "init ok",
            "validate.out": "valid",
            "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
        action="plan_destroy",
        run_id="1700000000000.deadbeef",
        repo_name="org/repo",
        pr_number=5,
    )
    assert rendered.startswith("### ⚠️ Destroy plan for `infra/good`: 1 to destroy")
    assert "comment `tf destroy infra/good`" in rendered
    assert "tf apply" not in rendered


def test_folder_comment_plan_puts_scan_text_one_click_away():
    artifacts = {name: _fixture_text(name) for name in ("init.out", "validate.out", "tf/plan.out", "tfsec.json", "infracost.json")}
    artifacts |= {"tfsec.output": "Result #1 HIGH public bucket", "infracost.output": "OVERALL TOTAL $12.50"}
    rendered = folder_comment("infra/good", {"status": "succeeded", "account_id": "123456789012"}, artifacts, action="plan")

    _, block = rendered.split("<summary>Security findings and cost</summary>", 1)
    assert "Result #1 HIGH public bucket" in block and "OVERALL TOTAL $12.50" in block


def test_folder_comment_report_cannot_be_applied():
    artifacts = {
        name: _fixture_text(name)
        for name in (
            "init.out",
            "validate.out",
            "tf/plan.out",
            "tfsec.json",
            "infracost.json",
        )
    }
    artifacts["tfsec.output"] = _fixture_text("tfsec.json")
    rendered = folder_comment(
        "infra/good",
        {"status": "succeeded", "account_id": "123456789012"},
        artifacts,
        action="report",
        existing_names=frozenset(artifacts),
        tmp_bucket="tmp-bucket",
        region="us-east-1",
    )
    assert rendered.startswith("### Report for `infra/good`: 1 to add, 1 to change\n")
    assert "a report cannot be applied. To prepare an apply, comment `tf plan infra/good`" in rendered
    assert "```diff" in rendered
    assert "<summary>Security findings</summary>" in rendered


def test_folder_comment_null_error_renders_unknown_error():
    rendered = folder_comment("terraform/eu-west-1", {"succeeded": False, "error": None, "account_id": "123456789012"}, {})
    assert "unknown error" in rendered
    assert "None" not in rendered


def test_folder_comment_uses_derived_error_when_present():
    rendered = folder_comment(
        "terraform/eu-west-1",
        {"succeeded": False, "error": "api error AccessDenied: iam:GetRole", "account_id": "123456789012"},
        {},
    )
    assert "iam:GetRole" in rendered
    assert "unknown error" not in rendered


def test_command_context_block_redacts_confirm_token():
    block = command_context_block(
        action="destroy",
        comment_body="tf destroy confirm super-secret-token",
        comment_id=42,
        comment_link="https://github.com/org/repo/pull/1#issuecomment-42",
        run_id="run-1",
        commit_hash="a" * 40,
    )
    assert "### openci-tf command" in block
    assert "super-secret-token" not in block
    assert "confirm <redacted>" in block
    assert "- triggering comment: [42]" in block


def test_closed_pr_rejection_comment_does_not_echo_confirm_token():
    body = closed_pr_rejection_comment(
        comment_id=99,
        comment_link="https://github.com/org/repo/pull/1#issuecomment-99",
        comment_body="tf destroy confirm abcdef123456",
    )
    assert body.startswith("openci-tf ignored")
    assert "abcdef123456" not in body
    assert "confirm <redacted>" in body
