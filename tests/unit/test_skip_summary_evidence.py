# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Blocked skip rows must not emit fake plan, setup, or scan evidence disclosures."""

from __future__ import annotations

import pytest

from src.domain.formatters.artifacts import summary

_ACCOUNT = "123456789012"


def _busy_folder(name: str) -> dict:
    return {
        "folder": name,
        "account_id": _ACCOUNT,
        "status": "in_progress",
        "succeeded": None,
    }


def _skipped_folder(name: str) -> dict:
    return {
        "folder": name,
        "account_id": _ACCOUNT,
        "status": "skipped",
        "succeeded": None,
    }


@pytest.mark.parametrize("action", ["plan", "drift", "report"])
def test_wholly_blocked_summaries_are_table_only(action: str) -> None:
    outcomes = [_busy_folder(f"infra/f{i}") for i in range(50)]
    body = summary(outcomes, {}, action=action)
    assert body.startswith(f"## ")
    assert "⏭️ blocked" in body
    assert "<details>" not in body
    assert "unavailable" not in body.lower()
    assert "not available" not in body.lower()
    assert body.count("<summary>") == 0


def test_skipped_rows_use_dash_cells_not_unknown_icons() -> None:
    outcomes = [_skipped_folder("infra/skip")]
    body = summary(outcomes, {}, action="plan")
    row = next(line for line in body.splitlines() if "`infra/skip`" in line and line.startswith("|"))
    assert "⏭️ not run" in row
    assert "| — |" in row or row.count("—") >= 3


def test_mixed_summary_keeps_evidence_only_for_finished_folders() -> None:
    outcomes = [
        _busy_folder("infra/blocked"),
        {
            "folder": "infra/done",
            "account_id": _ACCOUNT,
            "status": "succeeded",
            "succeeded": True,
        },
    ]
    artifacts = {
        "infra/done": {
            "init.out": "Terraform has been successfully initialized!",
            "validate.out": "Success! The configuration is valid.",
            "tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
    }
    body = summary(outcomes, artifacts, action="plan")
    assert body.count("<details>") == body.count("</details>")
    assert body.count("infra/blocked") >= 1
    blocked_section = body.split("`infra/blocked`", 1)[1]
    assert "<details>" not in blocked_section.split("`infra/done`", 1)[0]
    assert "<summary>Plan" in body or "<summary>infra/done" in body