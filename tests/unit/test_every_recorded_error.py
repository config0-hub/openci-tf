# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every error that a tool printed reaches the record, the comment and only the callers who may read it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from src.domain.engine.failure_details import parse_failure_details
from src.domain.formatters.artifacts import folder_comment, pipeline_failure_comment
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from tests.unit.test_outcome_evidence import _Folder
from tests.unit.test_plan_summary import _api_row, registry  # noqa: F401

_ACCOUNT = "123456789012"

_TWO = """
Error: Invalid combination of arguments

Two sizes are set for one instance.

Error: Missing required argument

  on main.tf line 25, in resource "aws_instance" "web":
  25: resource "aws_instance" "web" {

The argument "type" is required, but no definition was found.

Error: Unsupported argument

  on main.tf line 27, in resource "aws_instance" "web":
  27:   size = "token=aabbccdd"

An argument named "size" is not expected here.
"""


def _many(count: int) -> str:
    return "".join(
        f'\nError: Unsupported argument {index}\n\n  on m{index:02}.tf line {index}, in locals:\n  1: x\n\nNot expected here.\n'
        for index in range(1, count + 1)
    )


def _comment(details: dict[str, Any], action: str = "plan") -> str:
    outcome = {"account_id": _ACCOUNT, "status": "failed", "succeeded": False, "error": "step failed", "failure_details": details}
    return folder_comment("infra/a", outcome, {}, action=action)


def test_each_error_is_shown_with_its_own_place() -> None:
    details = {"stage": "validate", **parse_failure_details(_TWO)}
    # The fields that readers of one error use stay where they were.
    assert (details["summary"], details["file"], details["line"]) == ("Missing required argument", "main.tf", 25)
    assert [error.get("line") for error in details["errors"]] == [25, 27, None]
    comment = _comment(details)
    assert "**3 errors during validate:**" in comment
    first, second, third = (comment.index(f"**Error {number}:**") for number in (1, 2, 3))
    assert "`Missing required argument`  \n**Where:** `main.tf` line 25" in comment[first:second]
    assert "`Unsupported argument`  \n**Where:** `main.tf` line 27" in comment[second:third]
    assert "`Invalid combination of arguments`" in comment[third:]
    assert "**Next:** fix the cause, then comment `tf plan infra/a`" in comment
    # A source line can hold a value, so it is never repeated.
    assert "aabbccdd" not in json.dumps(details) + comment and "not shown" not in comment


def test_one_error_keeps_its_short_form() -> None:
    details = parse_failure_details("Error: Invalid value\n\n  on main.tf line 3, in locals:\n\nWrong.\n")
    assert "errors" not in details
    assert "**Error during plan:** `Invalid value`" in _comment({"stage": "plan", **details})


@pytest.mark.parametrize("secret", ["password = \"hunter2-sample\"", "token: Bearer hunter2-sample"])
def test_a_later_error_is_redacted_before_it_is_cut(secret: str) -> None:
    text = f"{_TWO}\nError: refused {'x' * 230} {secret}\n\n{'y' * 240} {secret}\n"
    details = parse_failure_details(text)
    assert details["error_count"] == 4 and len(details["errors"]) == 4
    assert "hunter2" not in json.dumps(details)


def test_errors_over_the_limit_are_counted_and_not_hidden() -> None:
    details = {"stage": "plan", **parse_failure_details(_many(20))}
    assert details["error_count"] == 20 and len(details["errors"]) == 16
    comment = _comment(details)
    assert "**20 errors during plan:**" in comment and "`m16.tf` line 16" in comment and "`m17.tf`" not in comment
    assert "4 more errors are not shown here." in comment


def test_a_record_of_an_older_release_does_not_claim_to_be_complete() -> None:
    comment = _comment({"stage": "plan", "summary": "First", "file": "main.tf", "line": 1, "error_count": 2})
    assert "**2 errors during plan:**" in comment and "1 more error is not shown here." in comment


def test_ten_failed_folders_fit_one_comment_with_their_next_step() -> None:
    details = {"stage": "apply", **parse_failure_details(_many(20).replace("Not expected here.", "z" * 400))}
    folders = [f"infra/{index}" for index in range(10)]
    rows = [{"folder": folder, "account_id": _ACCOUNT, "status": "failed", "failure_details": details} for folder in folders]
    comment = pipeline_failure_comment(
        action="apply", failed_step="RunFoldersSequential", failure_label="RunFoldersSequential", folders=folders,
        rows=rows, reason=None, console_url=None,
    )
    assert len(comment) < _MAX_COMMENT_CHARS - 10_000
    assert comment.count("**20 errors during apply:**") == comment.count("17 more errors are not shown here.") == 10
    assert "**Next:** do not repeat the apply yet." in comment


@pytest.mark.parametrize("failed_step", ["RunFoldersSequential", "RenderPR"])
def test_a_stopped_change_of_one_failed_folder_shows_every_error(failed_step: str) -> None:
    """This is the usual comment of a failed apply. A folder that succeeded does not shorten it."""
    details = {"stage": "apply", **parse_failure_details(_many(5))}
    rows = [
        {"folder": "infra/a", "account_id": _ACCOUNT, "status": "succeeded"},
        {"folder": "infra/b", "account_id": _ACCOUNT, "status": "failed", "failure_details": details},
    ]
    comment = pipeline_failure_comment(
        action="apply", failed_step=failed_step, failure_label=failed_step, folders=["infra/a", "infra/b"],
        rows=rows, reason=None, console_url=None,
    )
    assert "**5 errors during apply:**" in comment and "not shown here" not in comment
    assert all(f"`m{number:02}.tf` line {number}" in comment for number in range(1, 6))


def test_the_api_lists_every_error_only_for_callers_who_may_read_output(
    monkeypatch: pytest.MonkeyPatch, registry: Any,  # noqa: F811
) -> None:
    folder = _Folder(monkeypatch, registry, "plan", {"init.out": "ok\n", "validate.out": _TWO})
    folder.collect(error="step failed with exit code 1")
    full = _api_row(monkeypatch)["failure_details"]
    assert [error["summary"] for error in full["errors"]] == [
        "Missing required argument", "Unsupported argument", "Invalid combination of arguments"
    ]
    assert full["errors"][1]["line"] == 27 and "aabbccdd" not in json.dumps(full)
    limited = _api_row(monkeypatch, classes=("manifest",))["failure_details"]
    assert limited == {"stage": "validate", "file": "main.tf", "line": 25, "error_count": 3}


def test_the_api_masks_a_stored_error_again(monkeypatch: pytest.MonkeyPatch, registry: Any) -> None:  # noqa: F811
    folder = _Folder(monkeypatch, registry, "plan", {"validate.out": _TWO})
    folder.collect(error="step failed with exit code 1")
    stored = [item["failure_details"] for item in registry.items.values() if "failure_details" in item]
    assert stored
    for details in stored:
        details["errors"][1]["detail"] = "password = \"hunter2-sample\""
    assert "hunter2" not in json.dumps(_api_row(monkeypatch)["failure_details"])
