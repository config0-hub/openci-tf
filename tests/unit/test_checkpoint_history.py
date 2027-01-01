# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stored results of earlier pipeline steps, when a later step renders and saves them again."""
from __future__ import annotations

import json
from typing import Any

import pytest

from src.domain.formatters.artifacts import checkpoint_plan, stored_checkpoint_row
from src.domain.formatters.plan_diff import plan_diff
from src.domain.run.limits import MAX_FOLDER_PATH_LENGTH, MAX_FOLDERS_PER_REQUEST
from src.services.render import handler as render
from tests.helpers.fake_github import PR_NUMBER, REPO, FakeGitHub
from tests.unit.test_outcome_lifecycle import _apply_step, _registry, github, saved  # noqa: F401

_HIDDEN = "sample-hidden"
_TITLE = "Terraform will perform the following actions:\n\n"
_TOTALS = "Plan: 2 to add, 0 to change, 1 to destroy."
_PLAN = f"""{_TITLE}  # test_thing.a will be created
  + resource "test_thing" "a" {{
      + api_token = [
          + "{_HIDDEN}-one",
          + "{_HIDDEN}-two",
        ]
      + db_password = "{_HIDDEN}-three"
      + size = 5
    }}

  # test_thing.b will be destroyed
  - resource "test_thing" "b" {{
      - size = 7 -> null
    }}

{_TOTALS}"""
_SHOWN = [
    "+   # test_thing.a will be created",
    '+   + resource "test_thing" "a" {',
    '+       + api_token = "***"',
    '+       + db_password = "***"',
    "+       + size = 5",
    "      }",
    "",
    "-   # test_thing.b will be destroyed",
    '-   - resource "test_thing" "b" {',
    "-       - size = 7 -> null",
    "      }",
    "",
    f"  {_TOTALS}",
]


def _row(index: int = 1, folder: str = "infra/a", **plan: Any) -> dict[str, Any]:
    return {
        "checkpoint_index": index, "folder": folder, "account_id": "123456789012",
        "pinned_plan_artifact": "plan.tfplan", "replanned_after_prior": index > 1,
        "confirmation_status": "Confirmed ✅", "result_label": "Apply succeeded ✅", "succeeded": True, **plan,
    }


def _raw() -> dict[str, Any]:
    """The shape before ``plan_diff``, with the text that the tool printed."""
    return _row(plan_show_text=_PLAN)


def _diff() -> dict[str, Any]:
    """A stored diff whose secrets were not recognized when it was saved."""
    view = plan_diff(_PLAN, max_chars=6_000)
    assert _HIDDEN in view.text
    return _row(plan_diff=view.text, plan_omitted="Not shown: 1 resource (1 created).")


@pytest.mark.parametrize("old", [_raw, _diff])
def test_a_later_step_hides_secrets_in_the_comment_and_in_the_saved_rows(
    github: FakeGitHub, saved: dict[str, Any], monkeypatch: pytest.MonkeyPatch, old: Any  # noqa: F811
) -> None:
    _registry(monkeypatch, [])
    # An older release kept one comment for all steps, and this line named it.
    marker = f"comment_object_id: {REPO}:::pr-{PR_NUMBER}::apply:all"
    comment_id = github.add_comment("pat-owner", f"older comment with {_HIDDEN}-one\n\n{marker}")
    row = old()
    saved.update(comment_id=comment_id, checkpoint_rows=[row])
    _apply_step(2, "infra/b")
    _apply_step(3, "infra/c")

    second, body = github.bodies("pat-owner")
    assert comment_id not in github.comments and "**2 confirmed succeeded**" in second
    assert _HIDDEN not in second + body and _HIDDEN not in json.dumps(saved["checkpoint_rows"])
    assert "**3 confirmed succeeded**" in body
    # The rest of the evidence keeps its text and its colors.
    assert "```diff\n" + "\n".join(_SHOWN) + "\n```" in body
    stored = saved["checkpoint_rows"][0]
    assert stored["plan_diff"].split("\n") == _SHOWN and "plan_show_text" not in stored
    assert stored["plan_omitted"] == row.get("plan_omitted", "")
    assert {name: stored[name] for name in _row()} == _row()


def test_a_row_without_secrets_is_stored_as_it_was() -> None:
    for text in ("No changes.", _PLAN.replace("api_token", "items").replace("db_password", "label")):
        row = _row(**checkpoint_plan(text))
        assert stored_checkpoint_row(row) == row
    rejected = _row(**checkpoint_plan("[artifact rejected: not verified by the run manifest]"))
    assert stored_checkpoint_row(rejected) == rejected
    assert stored_checkpoint_row(_row()) == _row()
    once = stored_checkpoint_row(_diff())
    assert stored_checkpoint_row(once) == once


def test_a_secret_list_that_was_cut_does_not_hide_the_next_resource() -> None:
    row = _row(plan_omitted="Long entries are cut short.", plan_diff="\n".join([
        "-   # test_thing.a will be destroyed", '-   - resource "test_thing" "a" {', "-       - api_token = [",
        f'-           - "{_HIDDEN}-one",', "  ... 40 more lines of this resource not shown",
        "-   # test_thing.b will be destroyed", '-   - resource "test_thing" "b" {', "-       - size = 7 -> null", "      }",
    ]))
    shown = stored_checkpoint_row(row)["plan_diff"]
    assert _HIDDEN not in shown
    assert shown.split("\n")[2:] == [
        '-       - api_token = "***"', "  ... 40 more lines of this resource not shown",
        "-   # test_thing.b will be destroyed", '-   - resource "test_thing" "b" {', "-       - size = 7 -> null", "      }",
    ]


# A DynamoDB item counts UTF-8 bytes, attribute names included.
_MAX_ITEM_BYTES = 400 * 1024


def _wide_plan(character: str) -> str:
    creates = "".join(
        f'  # t.r{index} will be created\n  + resource "t" "r{index}" {{\n      + d = "{character * 400}"\n    }}\n\n'
        for index in range(60)
    )
    deletes = '  # t.old will be destroyed\n  - resource "t" "old" {\n    }\n\n'
    return f"{_TITLE}{creates}{deletes}Plan: 60 to add, 0 to change, 1 to destroy."


@pytest.mark.parametrize("character", ["x", "界", "😀"])
@pytest.mark.parametrize("steps", [20, MAX_FOLDERS_PER_REQUEST])
def test_the_history_of_every_step_fits_one_registry_item(character: str, steps: int) -> None:
    rows: list[dict[str, Any]] = []
    plan = _wide_plan(character)
    for step in range(1, steps + 1):
        outcome = {
            "folder": f"infra/{step:02d}-".ljust(MAX_FOLDER_PATH_LENGTH, "x"), "account_id": "123456789012",
            "status": "succeeded", "succeeded": True,
            "apply_result": {"totals": {"create": 60, "update": 0, "delete": 1}},
        }
        current = render._checkpoint_row_from_outcome(
            step_index=step, step_count=steps, action="apply", outcome=outcome, artifacts={"plan-show.out": plan}
        )
        rows = render._merge_checkpoint_rows([stored_checkpoint_row(row) for row in rows], current)

    assert len(json.dumps(rows, ensure_ascii=False).encode()) < _MAX_ITEM_BYTES - 1_024
    assert [row["checkpoint_index"] for row in rows] == list(range(1, steps + 1))
    for row in rows:
        assert row["succeeded"] is True and row["apply_result"] and len(row["plan_diff"].encode()) <= 6_000
        # Totals and deletions come first, and the note counts what is missing.
        assert "Plan: 60 to add" in row["plan_diff"] and "-   # t.old will be destroyed" in row["plan_diff"]
        missing = 60 - row["plan_diff"].count(" will be created")
        assert missing and row["plan_omitted"] == f"Not shown: {missing} resources ({missing} created)."
