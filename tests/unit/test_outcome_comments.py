# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What an operator reads first in a pull request comment, for both tools."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.domain.command.grammar import parse_command
from src.domain.engine.apply_result import parse_apply_result
from src.domain.engine.failure_details import parse_failure_details
from src.domain.formatters.artifacts import (
    bound_comment,
    checkpoint_plan,
    folder_comment,
    mutation_state,
    mutation_terminal_comment,
    pipeline_failure_comment,
    pipeline_mutation_aggregate_comment,
    pipeline_plan_preview_comment,
    summary,
)
from src.domain.formatters.outcome_text import actors_line
from src.services.run_folder import poll_done

_PLANS = Path("tests/fixtures/plan_text")
_APPLIES = Path("tests/fixtures/apply_text")
_TOOLS = ("terraform", "tofu")
_ACCOUNT = "123456789012"
_SCANNED = {"tfsec.json": '{"results":[]}', "infracost.json": '{"totalMonthlyCost":"0"}'}


def _plan(tool: str, name: str) -> str:
    return (_PLANS / f"{tool}-{name}.txt").read_text()


def _apply(tool: str, name: str) -> str:
    return (_APPLIES / f"{tool}-apply-{name}.txt").read_text()


def _outcome(folder: str = "infra/a", **fields: Any) -> dict[str, Any]:
    return {"folder": folder, "account_id": _ACCOUNT, "status": "succeeded", "succeeded": True, **fields}


def _comment(text: str, action: str = "plan", **fields: Any) -> str:
    name = "destroy.plan.out" if action == "plan_destroy" else "tf/plan.out"
    return folder_comment("infra/a", _outcome(**fields), {name: text, **_SCANNED}, action=action)


def _mutation(tool: str, name: str, *, action: str = "apply", succeeded: bool = True, **fields: Any) -> str:
    text = _apply(tool, name)
    details = parse_failure_details(text)
    return mutation_terminal_comment(
        **{
            "action": action,
            "folder": "infra/a",
            "account_id": _ACCOUNT,
            "commit_hash": "a" * 40,
            "succeeded": succeeded,
            "pinned_plan_artifact": "plan.tfplan",
            "console_url": "https://example.test/run",
            "codebuild_url": None,
            "codebuild_account_id": None,
            "plan_show_text": None,
            "plan_show_pointer": None,
            "error": None if succeeded else "command failed",
            "apply_result": parse_apply_result(text),
            "failure_details": {"stage": action, **details} if details else None,
            **fields,
        }
    )


# Plans


@pytest.mark.parametrize("tool", _TOOLS)
def test_plan_separates_deletion_from_replacement_and_keeps_the_native_totals(tool: str) -> None:
    visible = _comment(_plan(tool, "mixed")).split("<details>", 1)[0]
    assert visible.startswith("### ⚠️ Plan for `infra/a`: 1 to delete, 2 to replace, 1 to create, 2 to update\n")
    assert (
        "The plan prints this as 3 to add, 2 to change, 3 to destroy. A replacement counts as one add and one destroy."
        in visible
    )
    assert '- `terraform_data.each["b@x.com"]`: reason `because key ["b@x.com"] is not in for_each map`' in visible
    assert "- `terraform_data.cbd`: created first, then the old one is deleted" in visible
    assert "- `terraform_data.rep`: deleted first, then created again" in visible


@pytest.mark.parametrize("tool", _TOOLS)
def test_replacement_order_and_cause_are_absent_when_the_plan_does_not_print_them(tool: str) -> None:
    text = "  # test_thing.a must be replaced\n\nPlan: 1 to add, 0 to change, 1 to destroy.\n"
    name = "OpenTofu" if tool == "tofu" else "Terraform"
    comment = _comment(f"{name} will perform the following actions:\n\n{text}")
    assert "deleted first" not in comment and "created first" not in comment
    assert "reason" not in comment and "forced by" not in comment


@pytest.mark.parametrize("tool", _TOOLS)
def test_an_unchanged_plan_is_one_line(tool: str) -> None:
    assert _comment(_plan(tool, "no-changes")) == (
        "✅ **No changes in `infra/a`.** The infrastructure matches the configuration. "
        "Security: no findings · Cost: $0/mo"
    )


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("outputs-only", "no resource changes, output values change"),
        ("forget-and-move", "no resource changes, 1 to move, 1 to drop from state without deleting"),
    ],
)
def test_a_plan_without_resource_changes_is_not_called_clean(tool: str, name: str, words: str) -> None:
    comment = _comment(_plan(tool, name))
    assert comment.startswith(f"### Plan for `infra/a`: {words}\n")
    assert "✅" not in comment and "⚠️" not in comment
    # It is short, so it needs no click.
    assert "```diff" in comment.split("<details>", 1)[0]


def test_an_unreadable_or_rejected_plan_reads_as_unknown() -> None:
    for text in ("", "not a plan", "[artifact rejected: exceeds size limit]"):
        comment = _comment(text)
        assert comment.startswith("### ❔ Plan for `infra/a`: change totals unknown\n")
        assert "Do not read this as no changes." in comment
        assert "tf apply" not in comment


def test_denied_checks_block_the_apply_advice() -> None:
    checks = [{"status": "deny", "name": "rule", "message": "not allowed"}]
    comment = _comment("Plan: 1 to add, 0 to change, 0 to destroy.", checks=checks)
    assert "**Next:** resolve the failed plan checks, then comment `tf plan infra/a`." in comment
    assert "tf apply" not in comment
    listed = summary(
        [_outcome(checks=checks), _outcome("infra/b")],
        {name: {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.", **_SCANNED} for name in ("infra/a", "infra/b")},
        action="plan",
    )
    assert "`tf apply infra/b`" in listed


def test_drift_is_never_said_to_be_repaired() -> None:
    comment = _comment("Plan: 0 to add, 1 to change, 0 to destroy.", action="drift", drift_detected=True)
    assert comment.startswith("### ⚠️ Drift found in `infra/a`\n")
    assert "This check changed nothing, and openci-tf does not repair drift." in comment
    assert "`tf plan infra/a`" in comment and "tf apply" not in comment


def test_failed_read_run_shows_the_place_and_that_nothing_changed() -> None:
    details = {"stage": "plan", "summary": "Reference to undeclared resource", "file": "main.tf", "line": 12}
    comment = folder_comment(
        "infra/a", _outcome(status="failed", succeeded=False, error="exit 1", failure_details=details), {}, action="plan"
    )
    assert comment.startswith("### ❌ Plan failed for `infra/a`\n")
    assert "**Error during plan:** `Reference to undeclared resource`" in comment
    assert "**Where:** `main.tf` line 12" in comment
    assert "It changed no resources." in comment


def test_mobile_list_goes_from_unresolved_to_clean() -> None:
    texts = {
        "a-clean": "No changes. Your infrastructure matches the configuration.",
        "b-add": "Plan: 1 to add, 0 to change, 0 to destroy.",
        "c-delete": "Plan: 0 to add, 0 to change, 1 to destroy.",
        "d-unknown": "no totals",
    }
    outcomes = [_outcome(name) for name in texts]
    outcomes += [_outcome("e-failed", status="failed", succeeded=False), _outcome("f-busy", status="in_progress", succeeded=None)]
    listed = summary(outcomes, {name: {"tf/plan.out": text, **_SCANNED} for name, text in texts.items()}, action="plan")
    order = [listed.index(f"`{name}`: ") for name in ("e-failed", "d-unknown", "f-busy", "c-delete", "b-add", "a-clean")]
    assert order == sorted(order)
    assert "|" not in listed
    assert "⏳" not in listed
    assert "- 📝 `b-add`: 1 to add" in listed


# Applies and destroys


@pytest.mark.parametrize("tool", _TOOLS)
def test_apply_reports_the_totals_that_the_command_printed(tool: str) -> None:
    comment = _mutation(tool, "mixed")
    assert comment.startswith("## Apply succeeded ✅: `infra/a` in account `123456789012`\n")
    assert re.search(r"\*\*Result:\*\* \d+ added, \d+ changed, \d+ destroyed\. These totals come from the apply output\.", comment)


@pytest.mark.parametrize("tool", _TOOLS)
def test_destroy_reports_its_totals_although_the_tool_says_apply(tool: str) -> None:
    comment = _mutation(tool, "destroy", action="destroy")
    assert comment.startswith("## Destroy succeeded ✅: `infra/a`")
    assert re.search(r"0 added, 0 changed, [1-9]\d* destroyed\. These totals come from the destroy output\.", comment)


@pytest.mark.parametrize("tool", _TOOLS)
def test_partial_apply_says_what_finished_what_did_not_and_how_to_continue(tool: str) -> None:
    comment = _mutation(tool, "fail", succeeded=False)
    assert comment.startswith("## Apply failed ❌: `infra/a`")
    assert "**Completed before it stopped:** 1 created, 1 updated, 1 deleted." in comment
    assert '- `terraform_data.boom["a b"]`: create failed, and may be partly done' in comment
    assert "**Where:** `main.tf` line 19" in comment
    assert "do not repeat the apply yet" in comment
    assert comment.index("`tf plan infra/a`") < comment.index("`tf apply infra/a`")
    assert "succeeded" not in comment


def test_success_without_recorded_totals_says_so() -> None:
    comment = _mutation("terraform", "mixed", apply_result=None)
    assert "The apply finished without an error. Its totals were not recorded." in comment


def test_failure_without_recorded_operations_is_not_called_unchanged() -> None:
    comment = _mutation("terraform", "stale", succeeded=False, apply_result=None)
    assert "No completed change was recorded. That does not prove that nothing changed." in comment


def test_mutation_summary_shows_totals_and_what_stopped() -> None:
    done = {"totals": {"add": 2, "change": 0, "destroy": 1}, "completed": {"create": 2, "update": 0, "delete": 1}}
    partial = {"completed": {"create": 1, "update": 0, "delete": 0}}
    listed = summary(
        [_outcome("a", apply_result=done), _outcome("b", status="failed", succeeded=False, apply_result=partial)],
        action="apply",
    )
    assert listed.index("- ❌ `b`: stopped after 1 created, 0 updated, 0 deleted") < listed.index(
        "- ✅ `a`: 2 added, 0 changed, 1 destroyed"
    )


# A run that stopped before its normal result


def _stopped(rows: list[dict[str, Any]] | None, failed_step: str = "RunFoldersSequential", **fields: Any) -> str:
    return pipeline_failure_comment(
        **{
            "action": "apply",
            "failed_step": failed_step,
            "failure_label": failed_step,
            "folders": ["infra/a", "infra/b"],
            "rows": rows,
            "reason": None,
            "console_url": "https://example.test/run",
            **fields,
        }
    )


@pytest.mark.parametrize("tool", _TOOLS)
def test_stopped_apply_shows_each_folder_from_its_recorded_row(tool: str) -> None:
    text = _apply(tool, "fail")
    row = {
        "folder": "infra/a",
        "status": "failed",
        "outcome": {"error": "command failed"},
        "apply_result": parse_apply_result(text),
        "failure_details": {"stage": "apply", **(parse_failure_details(text) or {})},
    }
    comment = _stopped([row])
    assert comment.startswith("## Apply failed ❌: 2 folders\n")
    assert "**Completed before it stopped:** 1 created, 1 updated, 1 deleted." in comment
    assert "### ❔ `infra/b`\n\nNo result was recorded for this folder." in comment
    assert "`tf plan infra/a,infra/b`" in comment


def test_stopped_apply_without_a_recorded_failure_is_unknown_not_failed() -> None:
    for rows in (None, []):
        comment = _stopped(rows)
        assert comment.startswith("## Apply result unknown ❔: 2 folders\n")
        assert "changed nothing" not in comment
        assert "do not repeat the apply yet" in comment


def test_run_that_never_started_says_that_nothing_changed_and_why() -> None:
    comment = _stopped([], "ValidateAndResolve", reason="unknown folder: infra/z")
    assert "It did not start any folder, so this run changed nothing." in comment
    assert "unknown folder: infra/z" in comment


def test_finished_apply_whose_comment_failed_is_not_reported_as_failed() -> None:
    rows = [
        {"folder": name, "status": "succeeded", "outcome": {"succeeded": True},
         "apply_result": {"totals": {"add": 1, "change": 0, "destroy": 0}}}
        for name in ("infra/a", "infra/b")
    ]
    comment = _stopped(rows, "RenderPR")
    assert comment.startswith("## Apply succeeded ✅: 2 folders, but openci-tf could not post the normal result\n")
    assert comment.count("1 added, 0 changed, 0 destroyed") == 2
    assert "**Next:**" not in comment


def test_every_suggested_command_is_one_that_the_webhook_accepts() -> None:
    plan = "Plan: 1 to add, 0 to change, 1 to destroy."
    names = {"plan_destroy": "destroy.plan.out"}
    busy = {"status": "in_progress", "succeeded": None}
    failed = {"status": "failed", "succeeded": False}
    bodies = []
    for action in ("plan", "plan_destroy", "drift", "report"):
        for text in (plan, "no totals"):
            artifacts = {names.get(action, "tf/plan.out"): text, **_SCANNED}
            for fields in ({"drift_detected": True}, {}, busy, failed):
                outcomes = [_outcome(folder, **fields) for folder in ("infra/a", "infra/b")]
                bodies.append(folder_comment("infra/a", outcomes[0], artifacts, action=action))
                bodies.append(summary(outcomes, {"infra/a": artifacts, "infra/b": artifacts}, action=action))
    for action in ("apply", "destroy"):
        for step in ("ValidateAndResolve", "RunFoldersSequential"):
            bodies.append(_stopped([], step, action=action))
            bodies.append(_stopped([], step, action=action, folders=["infra/a"], pipeline="core", pipeline_step=2))
    commands = {command for body in bodies for command in re.findall(r"`(tf [^`]+)`", body)}
    assert len(commands) > 10
    for command in commands:
        parsed = parse_command(command)
        # A destroy outside a pipeline takes one folder.
        assert parsed.action != "destroy" or len(parsed.folders) <= 1, command


def _deadline_error() -> str:
    """Use the text that the poller really writes, so a change there fails these tests."""
    probe = SimpleNamespace(exec_id="run.child", attempt=0, submitted_at=1)
    return str(poll_done._expired(probe)["failure_reason"])  # type: ignore[arg-type]


def test_a_mutation_past_its_deadline_is_unknown_and_may_still_run() -> None:
    error = _deadline_error()
    row = {"folder": "infra/a", "status": "failed", "outcome": {"error": error}}
    stopped = _stopped([row], folders=["infra/a"])
    assert stopped.startswith("## Apply result unknown ❔: `infra/a`\n") and "### ❔ `infra/a`" in stopped
    outcome = _outcome(status="failed", succeeded=False, error=error)
    assert mutation_state(outcome) == "unknown"
    single = _mutation("tofu", "fail", succeeded=False, state="unknown", error=error, apply_result=None, failure_details=None)
    assert single.startswith("## Apply result unknown ❔: `infra/a`")
    for comment in (stopped, single):
        assert "may still be running" in comment and "Check that it has ended" in comment
        assert "before it stopped" not in comment and "Fix the cause" not in comment


def test_one_real_failure_still_names_the_folder_that_may_still_run() -> None:
    rows = [
        {"folder": "infra/a", "status": "failed", "outcome": {"error": "command failed"}},
        {"folder": "infra/b", "status": "failed", "outcome": {"error": _deadline_error()}},
    ]
    comment = _stopped(rows)
    assert comment.startswith("## Apply failed ❌: 2 folders\n")
    assert "### ❌ `infra/a`" in comment and "### ❔ `infra/b`" in comment
    assert "may still be running" in comment


@pytest.mark.parametrize("state", ["failed", "unknown"])
def test_recovery_and_cause_do_not_need_an_error_text(state: str) -> None:
    comment = _mutation("terraform", "fail", succeeded=False, state=state, error=None)
    assert "**Next:** do not repeat the apply yet." in comment and "`tf plan infra/a`" in comment
    assert "**Error during apply:**" in comment


def test_a_folder_that_did_not_run_gets_no_state_warning() -> None:
    comment = _mutation("terraform", "fail", succeeded=False, state="skipped", error="not started", apply_result=None, failure_details=None)
    assert "not started" in comment and "state may have changed" not in comment


def test_a_long_folder_list_is_never_cut_inside_a_command() -> None:
    folders = [f"infra/sample-environment/component-{number:02d}" for number in range(20)]
    busy = [_outcome(folder, status="in_progress", succeeded=None) for folder in folders]
    bodies = [summary(busy, {}, action=action) for action in ("plan", "plan_destroy")]
    bodies.append(summary([_outcome(folder) for folder in folders],
                          {folder: {"tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy."} for folder in folders}, action="plan"))
    for action in ("apply", "destroy"):
        bodies += [_stopped([], step, action=action, folders=folders) for step in ("ValidateAndResolve", "RunFoldersSequential")]
    for body in bodies:
        assert re.findall(r"`(tf [^`]+)`", body) == []
        assert "with the full paths of these folders, separated by commas. The command is too long to show here" in body


# Pipelines


def test_pipeline_preview_keeps_the_step_order_and_marks_the_risky_step() -> None:
    texts = {"a": "Plan: 1 to add, 0 to change, 0 to destroy.", "b": "Plan: 0 to add, 0 to change, 2 to destroy."}
    preview = pipeline_plan_preview_comment(
        [_outcome(name) for name in texts],
        {name: {"tf/plan.out": text} for name, text in texts.items()},
        steps=[["a"], ["b"]],
        pipeline="core",
    )
    assert preview.startswith("## ⚠️ Pipeline plan `core`: 2 to destroy, replacements included, 1 to add\n")
    assert preview.index("- Step 1/2 · 📝 `a`: 1 to add") < preview.index("- Step 2/2 · ⚠️ `b`: 2 to destroy")
    assert "comment `tf apply pipeline core`" in preview


def test_pipeline_preview_shows_an_unchanged_step_as_clean_without_a_scan() -> None:
    preview = pipeline_plan_preview_comment(
        [_outcome("a")], {"a": {"tf/plan.out": _plan("tofu", "no-changes")}}, steps=[["a"]], pipeline="core"
    )
    assert preview.startswith("## Pipeline plan `core`: no resource changes\n")
    assert "- Step 1/1 · ✅ `a`: no resource changes" in preview
    assert "**Next:**" not in preview and "```" not in preview


def test_stopped_pipeline_step_is_named_and_recovers_through_the_pipeline() -> None:
    comment = _stopped([], folders=["infra/a"], pipeline="core", pipeline_step=2)
    assert comment.startswith("## Apply result unknown ❔: pipeline `core` step 2\n")
    assert "`tf plan pipeline core`" in comment and "`tf apply pipeline core step 2`" in comment


@pytest.mark.parametrize("tool", _TOOLS)
def test_large_pipeline_preview_keeps_every_step_and_its_deletions(tool: str) -> None:
    name = "OpenTofu" if tool == "tofu" else "Terraform"
    created = "".join(f"  # test_new.n[{index}] will be created\n      + id = (known after apply)\n\n" for index in range(300))
    text = (
        f"{name} will perform the following actions:\n\n{created}  # test_old.gone will be destroyed\n\n"
        "Plan: 300 to add, 0 to change, 1 to destroy.\n"
    )
    folders = [f"infra/f{index}" for index in range(20)]
    preview = pipeline_plan_preview_comment(
        [_outcome(folder) for folder in folders],
        {folder: {"tf/plan.out": text} for folder in folders},
        steps=[[folder] for folder in folders],
    )
    bounded = bound_comment(preview, suffix="\n\nmarker")
    assert bounded == f"{preview}\n\nmarker"
    assert preview.count("-   # test_old.gone will be destroyed") == 20
    assert preview.count("Not shown: ") == 20
    _assert_closed(preview)


def test_checkpoint_rows_stored_by_an_older_version_still_render() -> None:
    row = {
        "checkpoint_index": 1, "folder": "infra/a", "account_id": _ACCOUNT, "confirmation_status": "Confirmed ✅",
        "result_label": "Apply succeeded ✅", "succeeded": True,
    }
    text = "Plan: 1 to add, 0 to change, 0 to destroy."
    old, new = (
        pipeline_mutation_aggregate_comment(
            action="apply", pipeline="core", checkpoint_count=1, checkpoint_rows=[{**row, **plan}]
        )
        for plan in ({"plan_show_text": text}, checkpoint_plan(text))
    )
    assert old == new and f"```diff\n  {text}\n```" in new


def test_many_checkpoints_drop_the_oldest_plans_and_keep_every_result() -> None:
    rows = [
        {
            "checkpoint_index": index, "folder": f"infra/f{index}", "account_id": _ACCOUNT,
            "confirmation_status": "Confirmed ✅", "result_label": "Apply succeeded ✅", "succeeded": True,
            **checkpoint_plan('      + name = "value"\n' * 2_000),
        }
        for index in range(1, 21)
    ]
    comment = pipeline_mutation_aggregate_comment(
        action="apply", pipeline="core", checkpoint_count=20, checkpoint_rows=rows
    )
    assert len(comment) <= 60_000
    assert all(f"- Step {index}/20 · `infra/f{index}`: Apply succeeded ✅" in comment for index in range(1, 21))
    assert "<summary>Step 20/20" in comment and "<summary>Step 1/20" not in comment
    assert "Comment truncated for GitHub size limits" in comment
    _assert_closed(comment)


# Untrusted text, people and size


def test_recorded_people_are_named_without_a_mention() -> None:
    both = actors_line({"requested_by": "sample-requester", "confirmed_by": "sample-confirmer"})
    assert both == "Requested by sample-requester. Confirmed by sample-confirmer."
    assert actors_line({"requested_by": "sample-user", "request_source": "pull_request"}) == (
        "Started by a pull request event from sample-user."
    )
    assert actors_line({}) == ""
    assert actors_line({"requested_by": "@all **x**"}) == ""


def test_untrusted_text_cannot_add_markup_or_a_marker() -> None:
    details = {
        "stage": "plan",
        "summary": "bad ` </details> <!-- x --> comment_object_id: org/repo",
        "address": 'test.a["`@someone`"]',
    }
    comment = folder_comment(
        "infra/a", _outcome(status="failed", succeeded=False, error="x", failure_details=details), {}, action="plan"
    )
    [line] = [line for line in comment.splitlines() if line.startswith("**Error during plan:**")]
    assert line.count("`") == 2 and "<!--" not in line and "comment_object_id:" not in comment


def _assert_closed(body: str) -> None:
    fences = [line for line in body.splitlines() if line.startswith("```")]
    assert len(fences) % 2 == 0
    assert body.count("<details>") == body.count("</details>")


@pytest.mark.parametrize("limit", [600, 1_000, 2_500, 9_000])
def test_last_size_guard_closes_what_it_cuts_and_keeps_the_marker(limit: int) -> None:
    body = "### Result\n\n<details>\n<summary>Plan</summary>\n\n```diff\n" + "+ line\n" * 3_000 + "```\n\n</details>\n\n**Next:** read it."
    bounded = bound_comment(body, max_chars=limit, suffix="\n\nmarker")
    assert len(bounded) <= limit
    assert bounded.endswith("\n\nmarker")
    assert "**Next:** read it." in bounded
    assert "Comment truncated for GitHub size limits" in bounded
    _assert_closed(bounded)


def test_last_size_guard_does_not_empty_a_small_block_for_nothing() -> None:
    body = "```\nTOTAL 1\n```\n" + "text\n" * 4_000
    bounded = bound_comment(body, max_chars=2_000)
    assert "TOTAL 1" in bounded and len(bounded) <= 2_000
