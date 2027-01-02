# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A request of many folders with large plans masks each plan text once, or not at all.

Masking is the slow part of a large plan, so a second pass can push 50 folders past the
Lambda time limit. These tests count the passes. They do not measure time.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.domain.engine import plan_details
from src.domain.formatters import artifacts, outcome_text
from src.domain.formatters.intent import folder_review
from src.domain.intent.models import FolderPlanPin
from src.domain.run.limits import MAX_FOLDERS_PER_REQUEST

_PIN = FolderPlanPin(
    folder="infra/a", source_run_id="1787000000000.abc12345", plan_sha256="b" * 64,
    plan_artifact_name="plan.tfplan", account_id="123456789012", tf_runtime="tofu:1.8.8", account_binding={},
)
_VAGUE = "3 to destroy, replacements included"


def _plan(deleted: int, replaced: int, *, totals: str = "", extra: str = "", lines: int = 1, tag: str = "x") -> str:
    """Return native plan text whose resources hold a labeled value."""
    text = "Terraform will perform the following actions:\n\n"
    for index in range(deleted + replaced):
        words, sign = ("will be destroyed", "-") if index < deleted else ("must be replaced", "-/+")
        attributes = "".join(f'      - note_{line} = "{tag}"\n' for line in range(lines))
        text += (
            f"  # test_thing.n[{index}] {words}\n  {sign} resource \"test_thing\" \"n\" {{\n"
            f'      - password = "sample-hidden-value"\n{attributes}    }}\n\n'
        )
    totals = totals or f"{replaced} to add, 0 to change, {deleted + replaced} to destroy"
    return f"{text}{extra}Plan: {totals}.\n"


@pytest.fixture
def masked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each whole text that is masked."""
    seen: list[str] = []
    real = plan_details.redact_plan_text

    def record(text: str) -> str:
        seen.append(text)
        return real(text)

    for module in (plan_details, artifacts, outcome_text):
        monkeypatch.setattr(module, "redact_plan_text", record)
    monkeypatch.setattr(outcome_text, "_RECENT_FACTS", type(outcome_text._RECENT_FACTS)())
    monkeypatch.setattr(outcome_text, "_RECENT_MASKED", type(outcome_text._RECENT_MASKED)())
    return seen


def _outcome(folder: str, **fields: Any) -> dict[str, Any]:
    return {"folder": folder, "account_id": "123456789012", "status": "succeeded", "succeeded": True, **fields}


@pytest.mark.parametrize(
    ("plan", "words", "names"),
    [
        (_plan(2, 0), "2 to delete", ["To delete: `test_thing.n[0]`, `test_thing.n[1]`"]),
        (_plan(1, 2), "1 to delete, 2 to replace",
         ["To delete: `test_thing.n[0]`", "To replace: `test_thing.n[1]`, `test_thing.n[2]`"]),
        # The details of this plan pass their size limit. Its headings still say exactly what it does.
        (_plan(200, 100, lines=12, tag="v" * 60), "200 to delete, 100 to replace", ["190 more", "90 more"]),
        (_plan(2, 0, totals="0 to add, 0 to change, 3 to destroy"), _VAGUE, []),
        (_plan(3, 0, totals="0 to add, 0 to change, 2 to destroy"), _VAGUE.replace("3", "2"), []),
        (_plan(2, 0, totals="0 to add, 0 to change, 3 to destroy", extra="  # test_thing.other will be rearranged\n\n"),
         _VAGUE, []),
        ("Plan: 0 to add, 0 to change, 3 to destroy.\n", _VAGUE, []),
    ],
    ids=["deletes", "both", "large", "heading-missing", "heading-extra", "heading-unknown", "no-headings"],
)
def test_the_prompt_counts_and_names_removals_without_masking_the_plan(
    masked: list[str], plan: str, words: str, names: list[str]
) -> None:
    review = folder_review(_PIN, "s3://sample/state", plan)

    assert review.words == words and len(review.names) == len(names)
    assert all(name in line for name, line in zip(names, review.names))
    # An unproven list is never shown as if it were complete.
    assert ("does not name every deletion" in review.warning) is (not names)
    assert masked == []
    assert "sample-hidden-value" not in "\n".join(review.lines())


def test_the_folder_comments_and_their_list_mask_each_plan_once(masked: list[str]) -> None:
    folders = [f"infra/{index:02d}" for index in range(MAX_FOLDERS_PER_REQUEST)]
    texts = {folder: {"tf/plan.out": _plan(1, 1, tag=folder)} for folder in folders}
    # A warm Lambda can still hold the facts of an earlier run.
    artifacts.folder_comment("old", _outcome("old"), {"tf/plan.out": texts[folders[0]]["tf/plan.out"]})
    masked.clear()
    outcome_text._RECENT_FACTS.clear()
    outcome_text._RECENT_MASKED.clear()

    comments = [artifacts.folder_comment(folder, _outcome(folder), texts[folder]) for folder in folders]
    listed = artifacts.summary([_outcome(folder) for folder in folders], texts)

    assert len(masked) == len(set(masked)) == len(folders)
    for folder, comment in zip(folders, comments):
        assert "1 to delete, 1 to replace" in comment and folder in comment
        assert f'note_0 = "{folder}"' in comment and "sample-hidden-value" not in comment
        assert f"`{folder}`" in listed and "-2" in listed


def test_the_pipeline_preview_masks_each_plan_once_even_when_it_cuts_it(masked: list[str]) -> None:
    folders = [f"infra/{index}" for index in range(5)]
    texts = {folder: {"tf/plan.out": _plan(20, 20, lines=12, tag=f"{folder} " + "v" * 60)} for folder in folders}
    # The last folder has a plan text and no recorded result.
    preview = artifacts.pipeline_plan_preview_comment(
        [_outcome(folder) for folder in folders[:-1]], texts, steps=[[folder] for folder in folders]
    )

    assert sorted(masked) == sorted(text["tf/plan.out"] for text in texts.values())
    assert "sample-hidden-value" not in preview
    assert preview.count("Plan output is cut to fit a GitHub comment.") == len(folders)
    assert preview.startswith("## ⚠️ Pipeline plan: 80 to delete, 80 to replace\n")


def test_what_stays_in_memory_has_no_text_and_no_value(masked: list[str]) -> None:
    artifacts.summary([_outcome("infra/a")], {"infra/a": {"tf/plan.out": _plan(1, 1, tag="sample-note")}})
    for index in range(MAX_FOLDERS_PER_REQUEST + 5):
        outcome_text.plan_facts(_plan(1, 0, tag=f"sample-note-{index}"))

    assert len(outcome_text._RECENT_FACTS) == MAX_FOLDERS_PER_REQUEST
    assert "sample-" not in repr(outcome_text._RECENT_FACTS)
