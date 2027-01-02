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
    unmerged_apply_intent_details,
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


def _findings(record: IntentRecord, plans: list[str], title: str) -> list[UnmergedApplyFinding]:
    return [
        UnmergedApplyFinding(
            folder, UnmergedApply(100_000 + index, 1_786_352_400, "unknown", title, "l" * 39), 2 if plan else None
        )
        for index, (folder, plan) in enumerate(zip(record.folders, plans, strict=True))
    ]


def _parts(record: IntentRecord, plans: list[str], title: str) -> tuple[list[FolderReview], str, str]:
    reviews = [
        folder_review(pin, _state(pin.folder), plan)
        for pin, plan in zip(record.folder_pins, plans, strict=True)
    ]
    findings = _findings(record, plans, title)
    warning = unmerged_apply_warning(_REPO, findings, record.action, brief=True) if title else ""
    details = unmerged_apply_intent_details(findings) if title else ""
    return reviews, warning, details


def _posted(record: IntentRecord, plans: list[str], title: str = "t" * 300) -> str:
    """Return the body GitHub receives, through the real request line and size limit."""
    reviews, warning, details = _parts(record, plans, title)
    request = intent_handler._request_line({
        "repo_name": _REPO, "pr_number": 1_000_000, "comment_id": 9_999_999_999,
        "comment_body": f"tf apply {','.join(record.folders)}",
    })
    body = intent_success_comment(
        record, reviews=reviews, warning=warning, request=request, unmerged_details=details,
    )
    posted: list[str] = []
    client = SimpleNamespace(create_comment=lambda _repo, _pr, text: posted.append(text) or 1)
    pull_request = intent_handler._PullRequest(
        _REPO, 7, {"ssm_openci_tf_github_token": "/token"}, github=lambda _path: ("token", client)
    )
    intent_handler._post_comment(pull_request, body)
    return posted[0]


def _assert_confirmable(body: str, record: IntentRecord, *, expect_unmerged: bool = True) -> None:
    assert len(body) <= _MAX_COMMENT_CHARS
    assert "Comment truncated" not in body
    assert body.startswith(f"## Confirm this {record.action}: ")
    assert find_confirm_intent_marker(body) == {"action": record.action, "token": record.token}
    found = classify_comment_body(body)
    assert found is not None and found.kind == "intent"
    assert "| Folder | Account | Changes |" in body
    # One command to copy, and the JSON block that automation reads is still the last thing.
    assert body.count(f"```\ntf {record.action} confirm {record.token}\n```") == 1
    assert body.count("**To confirm, post this command before 2023-11-14 22:23:20 UTC:**") == 1
    block = re.search(
        r"<details>\n<summary>Machine-readable confirmation</summary>\n\n```json\n(.*)\n```\n\n</details>\Z",
        body,
        re.DOTALL,
    )
    assert block is not None, body[-300:]
    assert json.loads(block[1]) == {
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    }
    assert f"- Pinned commit: `{record.commit_hash}`" in body
    assert body.count(f"`{_RUN}`") >= len(record.folders)
    for folder in record.folders:
        assert f"| `{folder}` | `123456789012` |" in body
        assert body.lower().count(f"state target `{bound_command_line(_state(folder))}`".lower()) >= 1
    if expect_unmerged:
        for index, folder in enumerate(record.folders):
            assert (
                f"[PR #{100_000 + index}](https://github.com/{_REPO}/pull/{100_000 + index}) — "
                "Merge status could not be checked"
            ) in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(
    ("plan", "shown"),
    [
        (_SAFE, "**1 to add**"),
        (_DELETES, "**2 to destroy, replacements included, 1 to add** ⚠️"),
        (_WIDEST, f"**{'9' * 12} to destroy, replacements included,"),
        (_REPLACES, "**10 to delete, 10 to replace** ⚠️"),
        (_UNKNOWN, "**change totals unknown** ⚠️"),
    ],
    ids=["safe", "deletes", "widest", "replaces", "unknown"],
)
def test_largest_request_keeps_every_state_target_and_warning(plan: str, shown: str, action: str) -> None:
    record = _record(_folders(), action)
    body = _posted(record, [plan] * len(record.folders))

    _assert_confirmable(body, record)
    assert body.count(shown) == len(record.folders)
    # Only the names give way, and the notice says so above the table.
    assert "a_b.c" not in body
    assert body.index(_NOTICE) < body.index("`infra/00-") if _NOTICE in body else True


def test_every_size_around_the_limit_stays_confirmable() -> None:
    shortened = set()
    for length in range(12, MAX_FOLDER_PATH_LENGTH + 1, 4):
        record = _record(_folders(length))
        body = _posted(record, [_REPLACES, _DELETES] * 25, title="")
        _assert_confirmable(body, record, expect_unmerged=False)
        names = body.count("To delete: ")
        assert names == (0 if _NOTICE in body else 25)
        shortened.add(_NOTICE in body)
    assert shortened == {False, True}


def test_a_prompt_that_fits_opens_with_what_it_changes() -> None:
    record = _record(["infra/a", "infra/b", "infra/c"])
    reviews, warning, details = _parts(record, [_SAFE, _REPLACES, _UNKNOWN], "Add queue")
    body = intent_success_comment(
        record, reviews=reviews, warning=warning, request="- Requested command: `tf apply`", unmerged_details=details,
    )
    payload = json.dumps({
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    })
    deleted = ", ".join(f"`a_b.c[{index}]`" for index in range(10))
    replaced = ", ".join(f"`a_b.c[{index}]`" for index in range(10, 20))
    resource = "\n".join([
        "- `infra/a` in account `123456789012`: **1 to add**",
        f"  - Plan from run `{_RUN}`, state target `{_state('infra/a')}`",
        "- ⚠️ `infra/b` in account `123456789012`: **10 to delete, 10 to replace**",
        f"  - To delete: {deleted}",
        f"  - To replace: {replaced}",
        f"  - Plan from run `{_RUN}`, state target `{_state('infra/b')}`",
        "- ⚠️ `infra/c` in account `123456789012`: **change totals unknown**",
        "  - **Warning:** Open the plan and check it for deletions and replacements.",
        f"  - Plan from run `{_RUN}`, state target `{_state('infra/c')}`",
    ])
    pin_rows = [
        f"- `{folder}`: pinned plan from run `{_RUN}`\n  - AWS account `123456789012`\n  - State target `{_state(folder)}`"
        for folder in record.folders
    ]
    pins = "\n".join([f"- Pinned commit: `{'a' * 40}`", "- Requested command: `tf apply`", *pin_rows])
    assert body == "\n\n".join([
        "## Confirm this apply: 3 folders\n<!-- openci-tf:intent action:apply token:0a1b2c3d -->",
        "| Folder | Account | Changes |\n"
        "|--------|---------|---------|\n"
        "| `infra/a` | `123456789012` | **1 to add** |\n"
        "| `infra/b` | `123456789012` | **10 to delete, 10 to replace** ⚠️ |\n"
        "| `infra/c` | `123456789012` | **change totals unknown** ⚠️ |",
        "**To confirm, post this command before 2023-11-14 22:23:20 UTC:**",
        "```\ntf apply confirm 0a1b2c3d\n```",
        f"Requested by {'l' * 39}. Commit `aaaaaaa`.",
        "<details>\n<summary>Resource changes and pins</summary>\n\n" + resource + "\n\n</details>",
        "<details>\n<summary>Earlier pull request on shared state</summary>\n\n" + warning + "\n\n" + details + "\n\n</details>",
        "<details>\n<summary>Pinned plans and state</summary>\n\n" + pins + "\n\n</details>",
        f"<details>\n<summary>Machine-readable confirmation</summary>\n\n```json\n{payload}\n```\n\n</details>",
    ])


def test_the_title_names_one_folder_and_the_pipeline_step() -> None:
    one = _record(["infra/a"], "destroy")
    step = replace(one, pipeline="core", step_index=2, step_count=3)
    titles = [
        intent_success_comment(record, reviews=_parts(record, [_SAFE], "")[0]).split("\n", 1)[0]
        for record in (one, step)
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


def test_intent_unmerged_block_uses_one_linked_line_per_pull_request() -> None:
    record = _record(["infra/a", "infra/b"])
    findings = _findings(record, [_SAFE, _SAFE], "ignored")
    warning = unmerged_apply_warning(_REPO, findings, "apply", brief=True)
    details = unmerged_apply_intent_details(findings)
    assert warning.count("pull/100000") == 1
    assert warning.count("pull/100001") == 1
    assert "PR author" not in warning
    assert "merge them" not in warning.lower()
    assert "`infra/a` applied" in details
    assert "`infra/b` applied" in details


def test_a_mixed_import_plan_keeps_its_exact_counts() -> None:
    plan = _REPLACES.replace("Plan: ", "  # a_b.old will be imported\n    resource \"a_b\" \"old\" {\n    }\n\nPlan: 1 to import, ")
    review = folder_review(_record(["infra/a"]).folder_pins[0], "s3://sample/state", plan)
    assert review.words == "10 to delete, 10 to replace, 1 to import"