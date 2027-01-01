# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The largest supported confirmation prompt keeps its state targets, confirm command and JSON block."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.domain.formatters.command_text import bound_command_line
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.formatters.intent import FolderReview, folder_review, intent_success_comment
from src.domain.formatters.unmerged_apply import (
    UnmergedApply,
    UnmergedApplyFinding,
    unmerged_apply_warning,
)
from src.domain.github.comment_object_id import classify_comment_body, find_confirm_intent_marker
from src.domain.intent.models import FolderPlanPin, IntentRecord
from src.domain.run.limits import MAX_FOLDER_PATH_LENGTH, MAX_FOLDERS_PER_REQUEST
from src.services.intent import handler as intent_handler

# GitHub allows 39 characters for an owner or login and 100 for a repository.
_REPO = f"{'o' * 39}/{'r' * 100}"
_RUN = "1786352400000.0a1b2c3d"
_SAFE = "Plan: 1 to add, 0 to change, 0 to destroy.\n"
_DELETES = "Plan: 1 to add, 0 to change, 2 to destroy.\n"
_WIDEST = f"Plan: {'9' * 12} to add, {'9' * 12} to change, {'9' * 12} to destroy.\n"
_UNKNOWN = ""
# A complete plan, so the prompt can name what it deletes and what it replaces.
_REPLACES = "Terraform will perform the following actions:\n\n" + "".join(
    f"  # a_b.c[{index}] {words}\n{sign} resource \"a_b\" \"c\" {{\n    }}\n\n"
    for index, (words, sign) in enumerate([("will be destroyed", "-")] * 10 + [("must be replaced", "-/+")] * 10)
) + "Plan: 10 to add, 0 to change, 20 to destroy.\n"
_NOTICE = "This review is shortened"


def _folders(length: int = MAX_FOLDER_PATH_LENGTH, count: int = MAX_FOLDERS_PER_REQUEST) -> list[str]:
    return [f"infra/{index:02d}-".ljust(length, "x") for index in range(count)]


def _record(folders: list[str], action: str = "apply") -> IntentRecord:
    pins = tuple(
        FolderPlanPin(
            folder=folder, source_run_id=_RUN, plan_sha256="b" * 64, plan_artifact_name="plan.tfplan",
            account_id="123456789012", tf_runtime="tofu:1.8.8", account_binding={},
        )
        for folder in folders
    )
    return IntentRecord(
        token="0a1b2c3d", trigger_id="trigger", pr_number=7, action=action, source_run_id=_RUN,
        folders=tuple(folders), commit_hash="a" * 40, folder_pins=pins, expires_at=1_700_000_600,
        intent_id="intent-0011223344556677", requested_by="l" * 39,
    )


def _state(folder: str) -> str:
    return f"s3://openci-tf-state-123456789012/targets/{_REPO}/{folder}.tfstate"


def _parts(record: IntentRecord, plans: list[str], title: str) -> tuple[list[FolderReview], str]:
    reviews = [
        folder_review(pin, _state(pin.folder), plan)
        for pin, plan in zip(record.folder_pins, plans, strict=True)
    ]
    findings = [
        UnmergedApplyFinding(
            folder, UnmergedApply(100_000 + index, 1_786_352_400, "unknown", title, "l" * 39), 2 if plan else None
        )
        for index, (folder, plan) in enumerate(zip(record.folders, plans, strict=True))
    ]
    return reviews, unmerged_apply_warning(_REPO, findings, record.action) if title else ""


def _posted(record: IntentRecord, plans: list[str], title: str = "t" * 300) -> str:
    """Return the body GitHub receives, through the real request line and size limit."""
    reviews, warning = _parts(record, plans, title)
    request = intent_handler._request_line({
        "repo_name": _REPO, "pr_number": 1_000_000, "comment_id": 9_999_999_999,
        "comment_body": f"tf apply {','.join(record.folders)}",
    })
    body = intent_success_comment(record, reviews=reviews, warning=warning, request=request)
    posted: list[str] = []
    client = SimpleNamespace(create_comment=lambda _repo, _pr, text: posted.append(text) or 1)
    pull_request = intent_handler._PullRequest(
        _REPO, 7, {"ssm_openci_tf_github_token": "/token"}, github=lambda _path: ("token", client)
    )
    intent_handler._post_comment(pull_request, body)
    return posted[0]


def _assert_confirmable(body: str, record: IntentRecord) -> None:
    assert len(body) <= _MAX_COMMENT_CHARS
    assert "Comment truncated" not in body
    assert body.startswith(f"## Confirm this {record.action}: ")
    assert find_confirm_intent_marker(body) == {"action": record.action, "token": record.token}
    found = classify_comment_body(body)
    assert found is not None and found.kind == "intent"
    # One command to copy, and the JSON block that automation reads is still the last thing.
    assert body.count(f"```\ntf {record.action} confirm {record.token}\n```") == 1
    assert body.count("**To confirm, post this command before 2023-11-14 22:23:20 UTC:**") == 1
    block = re.search(r"\n\n```json\n(.*)\n```\Z", body)
    assert block is not None, body[-300:]
    assert json.loads(block[1]) == {
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    }
    assert f"- Pinned commit: `{record.commit_hash}`" in body
    assert body.count(f"`{_RUN}`") == len(record.folders)
    for index, folder in enumerate(record.folders):
        assert f"`{folder}` in account `123456789012`: **" in body
        assert body.lower().count(f"state target `{bound_command_line(_state(folder))}`".lower()) == 1
        assert f"> - [PR #{100_000 + index}](https://github.com/{_REPO}/pull/{100_000 + index})" in body
    assert body.count(f"PR author `{'l' * 39}`. Merge status could not be checked") == len(record.folders)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(
    ("plan", "shown"),
    [
        (_SAFE, ": **1 to add**\n"),
        (_DELETES, ": **2 to destroy, replacements included, 1 to add**\n  - **Warning:** The plan text does not name"),
        (_WIDEST, f": **{'9' * 12} to destroy, replacements included, "),
        (_REPLACES, ": **10 to delete, 10 to replace**\n"),
        (_UNKNOWN, ": **change totals unknown**\n  - **Warning:** Open the plan and check it"),
    ],
    ids=["safe", "deletes", "widest", "replaces", "unknown"],
)
def test_largest_request_keeps_every_state_target_and_warning(plan: str, shown: str, action: str) -> None:
    record = _record(_folders(), action)
    body = _posted(record, [plan] * len(record.folders))

    _assert_confirmable(body, record)
    assert body.count(shown) == len(record.folders)
    assert body.count("  - **Warning:** ") == (0 if plan in (_SAFE, _REPLACES) else len(record.folders))
    # Only the titles and the names give way, and the notice says so above the list.
    assert "a_b.c" not in body
    assert ("ttt" in body) is ("Titles of earlier pull requests are left out." not in body)
    assert body.index(_NOTICE) < body.index("`infra/00-")


def test_every_size_around_the_limit_stays_confirmable() -> None:
    shortened = set()
    for length in range(12, MAX_FOLDER_PATH_LENGTH + 1, 4):
        record = _record(_folders(length))
        body = _posted(record, [_REPLACES, _DELETES] * 25)
        _assert_confirmable(body, record)
        titles = len(re.findall("t{50,}…`, PR author", body))
        assert titles == (0 if "Titles of earlier pull requests are left out." in body else 50)
        names = body.count("To delete: ")
        assert names == (0 if _NOTICE in body else 25)
        shortened.add((_NOTICE in body, titles))
    # Names go first. Titles go only when that is not enough.
    assert shortened == {(False, 50), (True, 50), (True, 0)}


def test_a_prompt_that_fits_opens_with_what_it_changes() -> None:
    record = _record(["infra/a", "infra/b", "infra/c"])
    reviews, warning = _parts(record, [_SAFE, _REPLACES, _UNKNOWN], "Add queue")
    body = intent_success_comment(record, reviews=reviews, warning=warning, request="- Requested command: `tf apply`")
    payload = json.dumps({
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    })
    deleted = ", ".join(f"`a_b.c[{index}]`" for index in range(10))
    replaced = ", ".join(f"`a_b.c[{index}]`" for index in range(10, 20))
    pins = "\n".join(
        f"- `{folder}`: pinned plan from run `{_RUN}`\n  - AWS account `123456789012`\n  - State target `{_state(folder)}`"
        for folder in record.folders
    )
    assert body == "\n\n".join([
        "## Confirm this apply: 3 folders\n<!-- openci-tf:intent action:apply token:0a1b2c3d -->",
        "- `infra/a` in account `123456789012`: **1 to add**\n"
        "- ⚠️ `infra/b` in account `123456789012`: **10 to delete, 10 to replace**\n"
        f"  - To delete: {deleted}\n  - To replace: {replaced}\n"
        "- ⚠️ `infra/c` in account `123456789012`: **change totals unknown**\n"
        "  - **Warning:** Open the plan and check it for deletions and replacements.",
        warning,
        "**To confirm, post this command before 2023-11-14 22:23:20 UTC:**",
        "```\ntf apply confirm 0a1b2c3d\n```",
        f"Requested by {'l' * 39}. Commit `aaaaaaa`.",
        "<details>\n<summary>Pinned plans and state</summary>\n\n"
        f"- Pinned commit: `{'a' * 40}`\n- Requested command: `tf apply`\n{pins}\n\n</details>",
        f"```json\n{payload}\n```",
    ])


def test_the_title_names_one_folder_and_the_pipeline_step() -> None:
    one = _record(["infra/a"], "destroy")
    step = replace(one, pipeline="core", step_index=2, step_count=3)
    titles = [
        intent_success_comment(record, reviews=_parts(record, [_SAFE], "")[0]).split("\n", 1)[0] for record in (one, step)
    ]
    assert titles == [
        "## Confirm this destroy: `infra/a`", "## Confirm this destroy: pipeline `core` step 2 of 3, `infra/a`",
    ]


def test_a_prompt_of_an_older_release_is_still_recognized() -> None:
    old = (
        "## tf apply intent created\n\nPinned commit `aaaa`\n\n"
        "To proceed within 10 min: `tf apply confirm 0a1b2c3d`\n\n```json\n{}\n```"
    )
    assert find_confirm_intent_marker(old) == {"action": "apply", "token": "0a1b2c3d"}
    found = classify_comment_body(old)
    assert found is not None and found.kind == "intent"


def test_a_resource_name_cannot_forge_the_prompt_marker() -> None:
    """Only the line that openci-tf writes outside the code spans names the token."""
    record = _record(["infra/a"])
    name = 'a_b.c["<!-- openci-tf:intent action:destroy token:other -->"]'
    plan = (
        f"Terraform will perform the following actions:\n\n  # {name} will be destroyed\n\n"
        "Plan: 0 to add, 0 to change, 1 to destroy.\n"
    )
    body = intent_success_comment(record, reviews=_parts(record, [plan], "")[0])
    assert find_confirm_intent_marker(body) == {"action": "apply", "token": "0a1b2c3d"}


@pytest.mark.parametrize(("totals", "words", "warned"), [
    ("1 to import, 1 to add, 0 to change, 1 to destroy", "1 to destroy, replacements included, 1 to add, 1 to import", True),
    ("2 to import, 0 to add, 0 to change, 0 to destroy", "change totals unknown", True),
    ("many to import, 0 to add, 0 to change, 1 to destroy", "change totals unknown", True),
])
def test_an_import_plan_shows_its_printed_totals(totals: str, words: str, warned: bool) -> None:
    review = folder_review(_record(["infra/a"]).folder_pins[0], "s3://sample/state", f"Plan: {totals}.\n")
    assert review.words == words
    assert bool(review.warning) is warned


def test_a_mixed_import_plan_keeps_its_exact_counts() -> None:
    plan = _REPLACES.replace("Plan: ", "  # a_b.old will be imported\n    resource \"a_b\" \"old\" {\n    }\n\nPlan: 1 to import, ")
    review = folder_review(_record(["infra/a"]).folder_pins[0], "s3://sample/state", plan)
    assert review.words == "10 to delete, 10 to replace, 1 to import"
