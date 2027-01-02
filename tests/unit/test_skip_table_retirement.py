# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests for blocked-folder rows in shared skip summary tables."""

from __future__ import annotations

import re

import pytest
from types import SimpleNamespace

from src.services.render import handler as render
from tests.helpers.fake_github import PR_NUMBER, REPO, FakeGitHub
from tests.unit import test_outcome_lifecycle as L

_RUN = L._RUN
_OTHER_RUN = L._OTHER_RUN
_PLAN = "Plan: 1 to add, 0 to change, 0 to destroy."


def _skip_summaries(bodies: list[str], *, action: str = "plan") -> list[str]:
    kind = L._comment_type(action)
    slot = f"{kind}:./skipped"
    return [
        body
        for body in bodies
        if body.rstrip().endswith(f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::{slot} -->")
    ]


def _summary_table_top(body: str) -> str:
    visible = body.partition("<details>\n<summary>Run details")[0]
    return visible.split("<details>", 1)[0]


def _row_for_folder(table: str, folder: str) -> str | None:
    for line in table.splitlines():
        if line.startswith("|") and f"`{folder}`" in line and not line.startswith("|--------"):
            if "| Folder |" in line:
                continue
            return line
    return None


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.setattr(render, "get_github_token", lambda _path: L._TOKEN)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda *_, **__: None)
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": _PLAN})
    return FakeGitHub(monkeypatch, pat=L._TOKEN)


def _post_mixed_skip_run(
    github: FakeGitHub,
    action: str,
    *,
    extra_busy: tuple[str, ...] = (),
) -> str:
    good = L._done("infra/c")
    bad = {**L._done("infra/d"), "status": "failed", "succeeded": False, "error": "x"}
    skipped = [L._busy("infra/a"), *(L._busy(folder) for folder in extra_busy)]
    render.handler(
        L._event(
            action,
            _OTHER_RUN,
            folders=["infra/c", "infra/d", "infra/a", *(folder for folder in extra_busy)],
            outcomes=[good, bad],
            skipped=skipped,
        ),
        None,
    )
    tables = _skip_summaries(github.bodies("pat-owner"), action=action)
    assert tables
    return tables[0]


@pytest.mark.parametrize(
    ("action", "result_fields", "expected_cell"),
    [
        ("plan", {"status": "failed", "succeeded": False, "error": "boom"}, "❌ failed"),
        ("drift", {"drift_detected": True}, "❌ drift"),
    ],
)
@pytest.mark.parametrize("holder_finishes_last", [False, True])
def test_blocked_table_row_matches_verified_result(
    github: FakeGitHub,
    action: str,
    result_fields: dict[str, object],
    expected_cell: str,
    holder_finishes_last: bool,
) -> None:
    table_body = _post_mixed_skip_run(github, action)
    row_before = _row_for_folder(table_body, "infra/a")
    assert row_before is not None and "⏭️ blocked" in row_before

    def post_holder_result() -> None:
        render.handler(
            L._event(
                action,
                _RUN,
                folders=["infra/a"],
                outcomes=[{**L._done("infra/a"), **result_fields}],
                skipped=[],
            ),
            None,
        )

    def refresh_skip_list() -> None:
        render.handler(
            L._event(
                action,
                _OTHER_RUN,
                folders=["infra/c", "infra/d", "infra/a"],
                outcomes=[L._done("infra/c"), L._done("infra/d")],
                skipped=[L._busy("infra/a")],
            ),
            None,
        )

    if holder_finishes_last:
        refresh_skip_list()
    post_holder_result()

    bodies = github.bodies("pat-owner")
    summaries = _skip_summaries(bodies, action=action)
    kind = L._comment_type(action)
    holder_marker = f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::{kind}:infra/a -->"
    holder = next((body for body in bodies if body.rstrip().endswith(holder_marker)), None)
    assert holder is not None
    assert len(summaries) == 1
    summary = summaries[0]
    row = _row_for_folder(summary, "infra/a")
    assert row is not None
    assert expected_cell in row
    assert "⏭️ blocked" not in row
    assert not re.search(r"\| ✅ \|", row)
    table_top = _summary_table_top(summary)
    assert "⏭️ blocked" not in table_top
    assert _SKIP_LIST_BUSY_ADVICE not in summary


def _assert_four_comment_mixed_plan_endstate(
    github: FakeGitHub,
    *,
    action: str,
    holder_folder: str = "infra/a",
) -> str:
    bodies = github.bodies("pat-owner")
    assert len(bodies) == 4
    summaries = _skip_summaries(bodies, action=action)
    assert len(summaries) == 1
    summary = summaries[0]
    table_top = _summary_table_top(summary)
    assert "| Folder |" in table_top
    assert "⏭️ blocked" not in table_top
    assert " skipped" not in summary.split("\n", 1)[0]
    assert "❌ failed" in (_row_for_folder(summary, "infra/d") or "")
    assert "✅ +1 ~0 -0" in (_row_for_folder(summary, "infra/c") or "")
    holder_id = _holder_comment_id(github, holder_folder, action=action)
    holder_row = _row_for_folder(summary, holder_folder)
    assert holder_row is not None
    assert f"issuecomment-{holder_id}" in holder_row
    return summary


_SKIP_LIST_BUSY_ADVICE = "Skipped folders have no result"


def test_mixed_table_survives_when_last_blocked_folder_is_answered(github: FakeGitHub) -> None:
    _post_mixed_skip_run(github, "plan")
    render.handler(
        L._event("plan", _RUN, folders=["infra/a"], outcomes=[L._done("infra/a")], skipped=[]),
        None,
    )
    summary = _assert_four_comment_mixed_plan_endstate(github, action="plan")
    assert "✅ +1 ~0 -0" in (_row_for_folder(summary, "infra/a") or "")


def _skip_summary_comment_ids(github: FakeGitHub, *, action: str) -> set[int]:
    kind = L._comment_type(action)
    marker_tail = f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::{kind}:./skipped -->"
    return {
        comment_id
        for comment_id, comment in github.comments.items()
        if comment["body"].rstrip().endswith(marker_tail)
    }


def _holder_comment_id(github: FakeGitHub, folder: str, *, action: str) -> int:
    kind = L._comment_type(action)
    marker_tail = f"<!-- comment_object_id: {REPO}:::pr-{PR_NUMBER}::{kind}:{folder} -->"
    for comment_id, comment in github.comments.items():
        if comment["body"].rstrip().endswith(marker_tail):
            return comment_id
    raise AssertionError(f"no holder result for {folder}")


def _run_probe_b_shape(
    github: FakeGitHub,
    action: str,
    result_fields: dict[str, object],
    *,
    two: bool,
) -> None:
    good = L._done("infra/c")
    bad = {**L._done("infra/d"), "status": "failed", "succeeded": False, "error": "x"}
    skipped = [L._busy("infra/a")] + ([L._busy("infra/b")] if two else [])
    folder_list = ["infra/c", "infra/d", "infra/a"] + (["infra/b"] if two else [])
    render.handler(
        L._event(action, _OTHER_RUN, folders=folder_list, outcomes=[good, bad], skipped=skipped),
        None,
    )
    render.handler(
        L._event(
            action,
            _RUN,
            folders=["infra/a"],
            outcomes=[{**L._done("infra/a"), **result_fields}],
            skipped=[],
        ),
        None,
    )


def test_drift_verified_with_zero_plan_text_updates_skip_table_to_drift_not_clean(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    zero_plan = "Plan: 0 to add, 0 to change, 0 to destroy."
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"tf/plan.out": zero_plan})
    render.handler(
        L._event(
            "drift",
            _OTHER_RUN,
            folders=["infra/c", "infra/d", "infra/a"],
            outcomes=[
                L._done("infra/c"),
                {**L._done("infra/d"), "status": "failed", "succeeded": False, "error": "x"},
            ],
            skipped=[L._busy("infra/a")],
        ),
        None,
    )
    render.handler(
        L._event(
            "drift",
            _RUN,
            folders=["infra/a"],
            outcomes=[{**L._done("infra/a"), "drift_detected": True}],
            skipped=[],
        ),
        None,
    )
    summary = _skip_summaries(github.bodies("pat-owner"), action="drift")[0]
    row = _row_for_folder(summary, "infra/a")
    assert row is not None
    assert "❌ drift" in row
    assert "✅ clean" not in row
    folder_body = next(
        body for body in github.bodies("pat-owner") if "infra/a · Drift ❌ drift" in body
    )
    assert zero_plan in folder_body or "0 to change" in folder_body
    assert "<summary>Drift ✅</summary>" not in folder_body


@pytest.mark.parametrize(
    ("action", "result_fields"),
    [
        ("plan", {"status": "failed", "succeeded": False, "error": "boom"}),
        ("drift", {"drift_detected": True}),
    ],
)
def test_probe_last_blocked_keeps_shared_summary_table(
    github: FakeGitHub, action: str, result_fields: dict[str, object]
) -> None:
    skip_ids_before = set()
    good = L._done("infra/c")
    bad = {**L._done("infra/d"), "status": "failed", "succeeded": False, "error": "x"}
    render.handler(
        L._event(action, _OTHER_RUN, folders=["infra/c", "infra/d", "infra/a"], outcomes=[good, bad], skipped=[L._busy("infra/a")]),
        None,
    )
    skip_ids_before = _skip_summary_comment_ids(github, action=action)
    assert len(skip_ids_before) == 1
    render.handler(
        L._event(
            action,
            _RUN,
            folders=["infra/a"],
            outcomes=[{**L._done("infra/a"), **result_fields}],
            skipped=[],
        ),
        None,
    )
    bodies = github.bodies("pat-owner")
    assert len(bodies) == 4
    assert _skip_summary_comment_ids(github, action=action) == skip_ids_before
    summary = _skip_summaries(bodies, action=action)[0]
    if action == "plan":
        assert "2 failed" in summary.split("\n", 1)[0]
        assert "❌ failed" in (_row_for_folder(summary, "infra/a") or "")
    else:
        assert "❌ drift" in (_row_for_folder(summary, "infra/a") or "")
    assert not any("⏭️ blocked" in _summary_table_top(body) for body in bodies if "| Folder |" in body)
    assert _SKIP_LIST_BUSY_ADVICE not in summary


def test_probe_two_blocked_updates_heading_and_folder_link(github: FakeGitHub) -> None:
    good = L._done("infra/c")
    bad = {**L._done("infra/d"), "status": "failed", "succeeded": False, "error": "x"}
    render.handler(
        L._event(
            "plan",
            _OTHER_RUN,
            folders=["infra/c", "infra/d", "infra/a", "infra/b"],
            outcomes=[good, bad],
            skipped=[L._busy("infra/a"), L._busy("infra/b")],
        ),
        None,
    )
    skip_ids_before = _skip_summary_comment_ids(github, action="plan")
    assert len(skip_ids_before) == 1
    stale_skip_id = next(iter(skip_ids_before))
    render.handler(
        L._event(
            "plan",
            _RUN,
            folders=["infra/a"],
            outcomes=[
                {**L._done("infra/a"), "status": "failed", "succeeded": False, "error": "boom"}
            ],
            skipped=[],
        ),
        None,
    )
    summaries = _skip_summaries(github.bodies("pat-owner"), action="plan")
    assert len(summaries) == 1
    assert _skip_summary_comment_ids(github, action="plan") == skip_ids_before
    summary = summaries[0]
    assert "2 failed" in summary.split("\n", 1)[0]
    assert "1 skipped" in summary.split("\n", 1)[0]
    assert "2 skipped" not in summary.split("\n", 1)[0]
    holder_id = _holder_comment_id(github, "infra/a", action="plan")
    row = _row_for_folder(summary, "infra/a")
    assert row is not None
    assert f"issuecomment-{holder_id}" in row
    assert f"issuecomment-{stale_skip_id}" not in row
    assert "❌ failed" in row


def test_two_blocked_holders_leave_one_summary_when_both_finish(github: FakeGitHub) -> None:
    _post_mixed_skip_run(github, "plan", extra_busy=("infra/b",))
    skip_id = next(iter(_skip_summary_comment_ids(github, action="plan")))
    render.handler(
        L._event(
            "plan",
            _RUN,
            folders=["infra/a"],
            outcomes=[{**L._done("infra/a"), "status": "failed", "succeeded": False, "error": "boom"}],
            skipped=[],
        ),
        None,
    )
    render.handler(
        L._event(
            "plan",
            _RUN,
            folders=["infra/b"],
            outcomes=[L._done("infra/b")],
            skipped=[],
        ),
        None,
    )
    bodies = github.bodies("pat-owner")
    assert len(bodies) == 5
    summaries = _skip_summaries(bodies, action="plan")
    assert len(summaries) == 1
    assert next(iter(_skip_summary_comment_ids(github, action="plan"))) == skip_id
    summary = summaries[0]
    table_top = _summary_table_top(summary)
    assert "⏭️ blocked" not in table_top
    assert " skipped" not in summary.split("\n", 1)[0]


_TFSEC_JSON = (
    '{"results":[{"severity":"HIGH","rule_id":"AVD-AWS-0180",'
    '"description":"Instance is exposed publicly.",'
    '"location":{"filename":"main.tf","start_line":9,"end_line":9}}]}'
)
_SCAN_ARTIFACTS = {
    "tf/plan.out": _PLAN,
    "init.out": "Terraform has been successfully initialized!",
    "validate.out": "Success! The configuration is valid.",
    "tfsec.json": _TFSEC_JSON,
    "tfsec.output": "HIGH finding",
    "infracost.json": '{"totalMonthlyCost":"12.5"}',
}


@pytest.mark.parametrize("holder_finishes_last", [False, True])
def test_blocked_row_updates_all_cells_from_verified_holder(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, holder_finishes_last: bool
) -> None:
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: dict(_SCAN_ARTIFACTS))
    table_body = _post_mixed_skip_run(github, "plan")
    assert "—" in (_row_for_folder(table_body, "infra/a") or "")

    def finish_holder() -> None:
        render.handler(
            L._event("plan", _RUN, folders=["infra/a"], outcomes=[L._done("infra/a")], skipped=[]),
            None,
        )

    def refresh_skip() -> None:
        render.handler(
            L._event(
                "plan",
                _OTHER_RUN,
                folders=["infra/c", "infra/d", "infra/a"],
                outcomes=[L._done("infra/c"), L._done("infra/d")],
                skipped=[L._busy("infra/a")],
            ),
            None,
        )

    if holder_finishes_last:
        refresh_skip()
    finish_holder()

    summary = _skip_summaries(github.bodies("pat-owner"), action="plan")[0]
    row = _row_for_folder(summary, "infra/a")
    assert row is not None
    parts = [part.strip() for part in row.split("|")]
    assert parts[2] == "✅"
    assert parts[3] == "✅ +1 ~0 -0"
    assert "HIGH" in parts[4]
    assert "12.50" in parts[5] or "$12.50" in parts[5]
    assert summary.count("<details>") == summary.count("</details>")
    assert "Plan ⏭️ blocked" not in summary
    assert "The plan text is not available here" not in _summary_table_top(summary)


def test_skip_only_table_removed_when_every_blocked_row_is_answered(
    github: FakeGitHub,
) -> None:
    """When the skip run posted no folder results, the shared table goes once holders answer every row."""
    render.handler(
        L._event(
            "plan",
            _OTHER_RUN,
            folders=["infra/a", "infra/b"],
            outcomes=[],
            skipped=[L._busy("infra/a"), L._busy("infra/b")],
        ),
        None,
    )
    assert "| Folder |" in _skip_summaries(github.bodies("pat-owner"))[0]
    render.handler(
        L._event("plan", _RUN, folders=["infra/a"], outcomes=[L._done("infra/a")], skipped=[]),
        None,
    )
    assert len(_skip_summaries(github.bodies("pat-owner"))) == 1
    render.handler(
        L._event("plan", _RUN, folders=["infra/b"], outcomes=[L._done("infra/b")], skipped=[]),
        None,
    )
    bodies = github.bodies("pat-owner")
    assert not _skip_summaries(bodies)
    assert L._folder_results(bodies, "infra/a", action="plan")
    assert L._folder_results(bodies, "infra/b", action="plan")


def test_one_blocked_folder_stays_while_sibling_still_busy(github: FakeGitHub) -> None:
    _post_mixed_skip_run(github, "plan", extra_busy=("infra/b",))
    render.handler(
        L._event(
            "plan",
            _RUN,
            folders=["infra/a"],
            outcomes=[{**L._done("infra/a"), "status": "failed", "succeeded": False, "error": "boom"}],
            skipped=[],
        ),
        None,
    )
    summaries = _skip_summaries(github.bodies("pat-owner"))
    assert len(summaries) == 1
    assert "❌ failed" in (_row_for_folder(summaries[0], "infra/a") or "")
    assert "⏭️ blocked" in (_row_for_folder(summaries[0], "infra/b") or "")