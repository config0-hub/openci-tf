# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stable layout checks for summary tables and collapsed folder comments."""

from src.domain.formatters.artifacts import folder_comment, summary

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
    setup = body.index("> <summary>Setup")
    plan = body.index("> <summary>Plan")
    security = body.index("> <summary>Security")
    assert setup < plan < security