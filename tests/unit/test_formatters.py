# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Golden tests for the artifact-driven Phase-2 PR formatter contract."""
from pathlib import Path

import pytest

from src.domain.formatters.artifacts import (
    closed_pr_rejection_comment,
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

_SETUP = {
    "init.out": "Terraform has been successfully initialized!",
    "validate.out": "Success! The configuration is valid.",
}


def _fixture_text(name: str) -> str:
    return (FIXTURES / _FIXTURE_FILES[name]).read_text()


def _with_setup(artifacts: dict[str, str]) -> dict[str, str]:
    return {**_SETUP, **artifacts}


def test_summary_plan_destroy_uses_destroy_output_and_security():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": _with_setup(
                {
                    "destroy.plan.out": "Plan: 0 to add, 0 to change, 2 to destroy",
                    "tfsec.json": '{"results":[]}',
                }
            )
        },
        action="plan_destroy",
    )
    assert "## Destroy plan of 1 folder" in rendered
    assert "| `infra/vpc` | ✅ | ✅ +0 ~0 -2 | — | — |" in rendered


def test_summary_plan_run_with_adds_only_shows_counts():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": _with_setup(
                {
                    "tf/plan.out": "Plan: 3 to add, 0 to change, 0 to destroy",
                    "tfsec.json": '{"results":[]}',
                    "infracost.json": '{"totalMonthlyCost":"0"}',
                }
            )
        },
        action="plan",
    )
    assert "| `infra/vpc` | ✅ | ✅ +3 ~0 -0 | ✅ none | ✅ $0/mo |" in rendered


def test_summary_plan_run_with_zero_delta_shows_no_changes():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account}],
        {
            "infra/vpc": _with_setup(
                {
                    "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
                    "tfsec.json": '{"results":[]}',
                    "infracost.json": '{"totalMonthlyCost":"0"}',
                }
            )
        },
        action="plan",
    )
    assert "| `infra/vpc` | ✅ | ✅ +0 ~0 -0 | ✅ none | ✅ $0/mo |" in rendered
    assert "without required review" not in rendered


def test_summary_drift_run_names_the_drift_and_says_nothing_was_repaired():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account, "drift_detected": True}],
        {"infra/vpc": _with_setup({"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"})},
        action="drift",
    )
    assert "| `infra/vpc` | ✅ | ❌ drift | — | — |" in rendered


def test_summary_drift_run_clean_when_verified_false():
    account = "123456789012"
    rendered = summary(
        [{"folder": "infra/vpc", "succeeded": True, "account_id": account, "drift_detected": False}],
        {
            "infra/vpc": _with_setup(
                {
                    "tf/plan.out": "Plan: 3 to add, 0 to change, 0 to destroy",
                    "tfsec.json": '{"results":[]}',
                    "infracost.json": '{"totalMonthlyCost":"0"}',
                }
            )
        },
        action="drift",
    )
    assert "| `infra/vpc` | ✅ | ✅ clean | — | — |" in rendered


@pytest.mark.parametrize(
    ("result", "plan_cell"),
    [
        ({"drift_detected": True}, "❌ drift"),
        ({"drift_detected": False}, "✅ clean"),
        ({}, "❔"),
        ({"drift_detected": 0}, "❔"),
        ({"drift_detected": "false"}, "❔"),
        ({"status": "unknown", "drift_detected": False}, "❔"),
        ({"status": "failed", "drift_detected": False}, "❌ failed"),
        ({"credential_expired": True, "drift_detected": False}, "❌ failed"),
        ({"succeeded": False, "drift_detected": True}, "❌ failed"),
        ({"status": "infrastructure_error", "drift_detected": False}, "❌ failed"),
    ],
)
def test_folder_and_pipeline_drift_use_collect_result_before_plan_text(result, plan_cell):
    folder = "infra/a"
    outcome = {"folder": folder, "account_id": "123456789012", "succeeded": True, **result}
    artifacts = _with_setup({"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"})
    comment = folder_comment(folder, outcome, artifacts, action="drift")
    assert comment.startswith("<details>") or comment.startswith("###")
    listed = summary([outcome], {folder: artifacts}, action="drift", steps=[[folder]])
    assert f"| `{folder}`" in listed and plan_cell in listed
    if result.get("drift_detected") is True and outcome.get("succeeded") is not False:
        assert "<summary>Drift ❌</summary>" in comment
        assert "<summary>Drift ✅</summary>" not in comment
    elif result.get("drift_detected") is None and outcome.get("succeeded") is not False:
        assert "<summary>Drift ❔</summary>" in comment


def test_drift_needs_no_text_and_report_still_uses_plan_counts():
    outcome = {"folder": "infra/a", "account_id": "123456789012", "succeeded": True, "drift_detected": True}
    assert "| `infra/a` |" in summary([outcome], action="drift")
    artifacts = {"infra/a": _with_setup({"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy"})}
    report = summary([outcome], artifacts, action="report")
    assert "`infra/a`" in report


def test_summary_table_uses_real_artifact_producer_shapes():
    account = "123456789012"
    rendered = summary(
        [
            {"folder": "good", "account_id": account, "succeeded": True},
            {"folder": "drift", "account_id": account, "succeeded": True},
            {"folder": "failed", "account_id": account, "status": "failed"},
            {"folder": "broken", "account_id": account, "status": "infrastructure_error"},
        ],
        {
            "good": _with_setup(
                {
                    "tf/plan.out": "not a plan",
                    "tfsec.json": '{"results":[]}',
                    "infracost.json": '{"totalMonthlyCost":"0"}',
                }
            ),
            "drift": _with_setup(
                {
                    "tf/plan.out": "Plan: 0 to add, 1 to change, 0 to destroy",
                    "tfsec.json": '{"results":[{"severity":"MEDIUM"}]}',
                    "infracost.json": '{"totalMonthlyCost":"12.50"}',
                }
            ),
        },
        action="plan",
    )
    assert "| `broken` |" in rendered and "❌ failed" in rendered
    assert "| `drift` |" in rendered and "✅ +0 ~1 -0" in rendered
    assert "| `good` |" in rendered and "❔" in rendered


def test_single_folder_bare_delivery_has_no_visible_summary_table():
    artifacts = _with_setup(
        {
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        }
    )
    rendered = folder_comment(
        "infra/a",
        {"status": "succeeded", "account_id": "123456789012", "succeeded": True},
        artifacts,
        action="plan",
    )
    before_details = rendered.split("<details>", 1)[0]
    assert "| Folder | Setup | Plan |" not in before_details


def test_single_folder_compact_delivery_shows_title_table_then_one_collapsed_block():
    artifacts = _with_setup(
        {
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        }
    )
    rendered = folder_comment(
        "infra/a",
        {"status": "succeeded", "account_id": "123456789012", "succeeded": True},
        artifacts,
        action="plan",
        include_compact_summary=True,
    )
    visible = rendered.split("<details>", 1)[0]
    assert visible.startswith("## Plan of 1 folder:")
    assert "| `infra/a` | ✅ | ✅ +1 ~0 -0 |" in visible
    assert rendered.count("| Folder | Setup | Plan |") == 1
    assert "<summary>infra/a · Plan" in rendered


def test_folder_comment_for_plan_starts_with_collapsed_summary():
    artifacts = _with_setup(
        {name: _fixture_text(name) for name in ("tf/plan.out", "tfsec.json", "infracost.json")}
    )
    rendered = folder_comment("infra/good", {"status": "succeeded", "account_id": "123456789012"}, artifacts, action="plan")
    assert rendered.startswith("<details>")
    assert "Plan ✅ +1 ~1 -0" in rendered
    assert "<summary>Setup ✅</summary>" in rendered
    assert "<summary>Security" in rendered


def test_folder_comment_redacts_confirm_token_in_artifact_output():
    rendered = folder_comment(
        "infra/good",
        {"status": "succeeded", "account_id": "123456789012"},
        _with_setup(
            {
                "tf/plan.out": 'output message = "confirm abc123"',
                "tfsec.json": '{"results":[]}',
                "infracost.json": '{"totalMonthlyCost":"0"}',
            }
        ),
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
        _with_setup(
            {
                "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy",
                "tfsec.json": '{"results":[]}',
            }
        ),
        action="plan_destroy",
        run_id="1700000000000.deadbeef",
        repo_name="org/repo",
        pr_number=5,
    )
    assert "Plan ✅ +0 ~0 -1" in rendered
    assert "<summary>Plan" in rendered


def test_folder_comment_plan_puts_scan_text_one_click_away():
    artifacts = _with_setup(
        {name: _fixture_text(name) for name in ("tf/plan.out", "tfsec.json", "infracost.json")}
    )
    artifacts |= {"tfsec.output": "Result #1 HIGH public bucket", "infracost.output": "OVERALL TOTAL $12.50"}
    rendered = folder_comment("infra/good", {"status": "succeeded", "account_id": "123456789012"}, artifacts, action="plan")
    assert "Result #1 HIGH public bucket" in rendered
    assert "OVERALL TOTAL $12.50" in rendered


def test_folder_comment_report_cannot_be_applied():
    artifacts = _with_setup({name: _fixture_text(name) for name in ("tf/plan.out", "tfsec.json", "infracost.json")})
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
    assert rendered.startswith("## Report of 1 folder:")
    assert "| `infra/good` |" in rendered
    assert "```diff" in rendered
    assert "**Next:**" not in rendered
    assert "tf apply" not in rendered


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


def test_closed_pr_rejection_comment_does_not_echo_confirm_token():
    body = closed_pr_rejection_comment(
        comment_link="https://github.com/org/repo/pull/1#issuecomment-99",
        comment_body="tf destroy confirm abcdef123456",
    )
    assert body.startswith("openci-tf ignored")
    assert "[your comment](https://github.com/org/repo/pull/1#issuecomment-99)" in body
    assert "abcdef123456" not in body
    assert "confirm <redacted>" in body