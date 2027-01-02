# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The largest pipeline previews keep their totals, risks, warnings and summary table, and say what they leave out."""
from __future__ import annotations

import re
from typing import Any

import pytest

from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS, _TRUNCATION_NOTE
from src.domain.formatters.unmerged_apply import UnmergedApply
from src.domain.run.limits import MAX_FOLDER_PATH_LENGTH, MAX_FOLDERS_PER_REQUEST
from src.platform.aws import run_registry
from src.services.render import handler as render
from tests.unit.test_plan_details import _long_plan, _resources
from tests.unit.test_verified_comment_evidence import (  # noqa: F401  (fixtures)
    _RUN,
    _event,
    _post,
    _stored,
    github,
    registry,
    stored,
)

_WARN = {"kind": "opa", "name": "openci.sample", "status": "warn", "message": "Review this. " * 60, "rules_commit": "b" * 40}


def _assert_no_operational_advice(body: str) -> None:
    assert "**Next:**" not in body
    assert "If a newer run of any step stopped" not in body
    assert "continue with `tf " not in body
    assert "comment `tf " not in body
    assert not re.findall(r"`(tf (?:apply|destroy) [^`]+)`", body)


def _preview_scope_note(action: str) -> str:
    if action == "plan_destroy":
        return "This preview shows only destroy plans, in reverse pipeline order."
    return "This preview shows only plans, in the order they interact."


def _plan(each: int, width: int) -> str:
    """``each`` deletions and as many replacements, with long resource names."""
    body = "".join(
        _resources(kind, 1, name=f"{kind[0]}{index}" + "x" * width) for kind in ("delete", "replace") for index in range(each)
    )
    return _long_plan(body, f"{each} to add, 0 to change, {2 * each} to destroy")


def _folders(count: int, length: int) -> list[str]:
    return [f"infra/{index:02d}-".ljust(length, "p") for index in range(count)]


@pytest.fixture
def preview(github: Any, stored: Any, registry: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """Post one preview through the real handler, with step 1 already applied."""
    monkeypatch.setattr(
        run_registry, "find_latest_successful_pipeline_checkpoint",
        lambda **key: {"pipeline_checkpoint_completed_at": 88} if key["step_index"] == 1 else None,
    )

    def post(action: str, folders: list[str], plan: str, **row: Any) -> str:
        runs = [_stored(stored, action, plan, folder) for folder in folders]
        for run in runs:
            registry[_RUN, run.folder] = run.row(**row)
        event = _event(action, *(run.outcome for run in runs), pipeline_plan_focus=True, steps=[[folder] for folder in folders])
        event["webhook_info"] |= {"pipeline": "core", "trigger_id": "sample-trigger", "comment_body": "tf plan pipeline core"}
        return _post(github, event)

    return post


def _assert_complete(body: str, action: str, folders: list[str], each: int) -> None:
    count = len(folders)
    order = "destroy order" if action == "plan_destroy" else "apply order"
    label = "Pipeline destroy plan" if action == "plan_destroy" else "Pipeline plan"
    assert len(body) <= _MAX_COMMENT_CHARS and _TRUNCATION_NOTE.strip() not in body
    assert f"## ⚠️ {label} `core`: {count * each} to delete, {count * each} to replace" in body
    assert f"**{count} folders, in {order}**" in body
    for index, folder in enumerate(folders, start=1):
        assert f"| {index}/{count} | `{folder}` | ⚠️ {each} to delete, {each} to replace |" in body
    _assert_no_operational_advice(body)
    assert "<summary>Scope of this preview</summary>" in body
    assert _preview_scope_note(action) in body
    assert body.count("<details>") == body.count("</details>") and body.count("<pre>") == body.count("</pre>")
    assert len(re.findall(r"^```", body, re.MULTILINE)) % 2 == 0
    assert body.count("\n<!-- comment_object_id:") == 1


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
@pytest.mark.parametrize(("count", "length", "each", "width"), [
    (20, 10, 10, 120), (20, 10, 10, 35), (MAX_FOLDERS_PER_REQUEST, 10, 10, 180),
    (MAX_FOLDERS_PER_REQUEST, MAX_FOLDER_PATH_LENGTH, 10, 180), (MAX_FOLDERS_PER_REQUEST, 100, 12, 20),
])
def test_a_large_preview_keeps_its_risks_and_next_step(
    preview: Any, action: str, count: int, length: int, each: int, width: int
) -> None:
    folders = _folders(count, length)
    body = preview(action, folders, _plan(each, width))
    _assert_complete(body, action, folders, each)
    # Each folder names at least one removal, or the comment counts the folders that name none.
    named = sum(f"`{folder}` removes:\n\n**To delete**\n" in body for folder in folders)
    unnamed = re.search(r"deleted and replaced resources of (\d+) folders? do not fit", body)
    assert named + (int(unnamed[1]) if unnamed else 0) == count


@pytest.mark.parametrize("count", [46, 48, MAX_FOLDERS_PER_REQUEST])
def test_plan_texts_that_do_not_fit_are_counted_and_can_be_found(preview: Any, count: int) -> None:
    folders = _folders(count, 15)
    plan = _long_plan(_resources("replace", 10, width=1_000) + _resources("create", 30, width=250), "40 to add, 0 to change, 10 to destroy")
    body = preview("plan", folders, plan)
    shown = body.count("```diff")
    left = re.search(
        r"> The plan text of (\d+) folders does not fit in this comment\. "
        r"Read `tf/plan\.out` of each folder in the files of run `(.+)`\.", body,
    )
    assert shown + (int(left[1]) if left else 0) == count
    assert left[2] == _RUN if left else count < MAX_FOLDERS_PER_REQUEST
    _assert_no_operational_advice(body)
    assert _preview_scope_note("plan") in body
    assert len(body) <= _MAX_COMMENT_CHARS and _TRUNCATION_NOTE.strip() not in body


def test_a_small_preview_shows_every_name_and_plan(preview: Any) -> None:
    body = preview("plan", _folders(3, 10), _plan(2, 5))
    _assert_complete(body, "plan", _folders(3, 10), 2)
    assert body.count("```diff") == 3 and "not fit" not in body and "more in the plan" not in body


def test_notices_and_checks_do_not_push_out_the_next_step(preview: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    numbers = iter(range(100_000, 200_000))
    monkeypatch.setattr(
        render.UnmergedApplyLookup, "for_run_folder",
        lambda *_: UnmergedApply(next(numbers), 1_786_352_400, "open", "t" * 300, "l" * 39),
    )
    monkeypatch.setattr(render, "_update_run_registry", lambda *_, **__: None)
    folders = _folders(MAX_FOLDERS_PER_REQUEST, 100)
    body = preview("plan", folders, _plan(10, 120), checks=[_WARN])
    _assert_complete(body, "plan", folders, 10)
    assert body.count("is not merged**") == 1 and body.count("- [PR #") == len(folders)
    assert all(f"warn | {folder[:12]}" in body for folder in folders)
