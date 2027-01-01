# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The largest supported confirmation prompt keeps its state targets, confirm command and JSON block."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from src.domain.formatters.command_text import bound_command_line
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.formatters.intent import _COMMAND_CONTEXT_CHARS, intent_plan_summary, intent_success_comment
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
# A complete plan whose warning separates deletions from replacements.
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


def _parts(record: IntentRecord, plans: list[str], title: str) -> tuple[list[str], str]:
    summaries = [
        intent_plan_summary(pin, _state(pin.folder), plan)
        for pin, plan in zip(record.folder_pins, plans, strict=True)
    ]
    findings = [
        UnmergedApplyFinding(
            folder, UnmergedApply(100_000 + index, 1_786_352_400, "unknown", title, "l" * 39), 2 if plan else None
        )
        for index, (folder, plan) in enumerate(zip(record.folders, plans, strict=True))
    ]
    return summaries, unmerged_apply_warning(_REPO, findings, record.action) if title else ""


def _posted(record: IntentRecord, plans: list[str], title: str = "t" * 300) -> str:
    """Return the body GitHub receives, through the real command context and size limit."""
    summaries, warning = _parts(record, plans, title)
    body = intent_handler._with_intent_command_context(
        {
            "repo_name": _REPO, "pr_number": 1_000_000, "comment_id": 9_999_999_999,
            "comment_body": f"tf apply {','.join(record.folders)}", "commit_hash": record.commit_hash,
        },
        record.action,
        intent_success_comment(record, plan_summaries=summaries, warning=warning),
        comment_removed=False,
        live_comment_suffix="cleanup deferred to terminal comment",
    )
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
    assert find_confirm_intent_marker(body) == {"action": record.action, "token": record.token}
    found = classify_comment_body(body)
    assert found is not None and found.kind == "intent"
    block = re.search(r"\n\n```json\n(.*)\n```\Z", body)
    assert block is not None, body[-300:]
    assert json.loads(block[1]) == {
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    }
    for index, folder in enumerate(record.folders):
        target = bound_command_line(_state(folder))
        assert (
            f"- `{folder}`: pinned plan from execution `{_RUN}`\n"
            f"  - AWS account `123456789012`\n  - State target `{target}`\n"
        ) in body
        assert f"> - [PR #{100_000 + index}](https://github.com/{_REPO}/pull/{100_000 + index})" in body
    assert body.count(f"PR author `{'l' * 39}`. Merge status could not be checked") == len(record.folders)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(
    ("plan", "shown"),
    [
        (_SAFE, "  - 1 to add, 0 to change, 0 to destroy\n"),
        (_DELETES, "2 to destroy\n  - **Warning** — This plan deletes resources.\n"),
        (_WIDEST, "9 to destroy\n  - **Warning** — This plan deletes resources.\n"),
        (_REPLACES, "20 to destroy\n  - **Warning** — This plan deletes 10 resources and replaces 10 resources.\n"),
        (_UNKNOWN, "  - **Warning** — change counts unknown.\n"),
    ],
    ids=["safe", "deletes", "widest", "replaces", "unknown"],
)
def test_largest_request_keeps_every_state_target_and_warning(plan: str, shown: str, action: str) -> None:
    record = _record(_folders(), action)
    body = _posted(record, [plan] * len(record.folders))

    _assert_confirmable(body, record)
    assert body.index(f"## tf {action} intent created") <= _COMMAND_CONTEXT_CHARS
    assert body.count(shown) == len(record.folders)
    # Only the titles and the repeated advice give way, and the notice says so above the list.
    assert "ttt" not in body
    assert "Titles of earlier pull requests are left out." in body
    assert body.count("for deletions and replacements.") == (2 if plan == _UNKNOWN else 1)
    assert body.index(_NOTICE) < body.index("- `infra/00-")


def test_every_size_around_the_limit_stays_confirmable() -> None:
    shortened = set()
    for length in range(60, MAX_FOLDER_PATH_LENGTH + 1):
        record = _record(_folders(length))
        body = _posted(record, [_DELETES] * 50, title="t" * 120)
        _assert_confirmable(body, record)
        titles = body.count(f" `{'t' * 120}`, PR author")
        assert titles == (0 if "Titles of earlier pull requests are left out." in body else 50)
        advice = body.count("The destroy count includes any replacements.")
        assert advice == (0 if _NOTICE in body else 50)
        shortened.add((_NOTICE in body, titles))
    # Repeated advice goes first. Titles go only when that is not enough.
    assert shortened == {(False, 50), (True, 50), (True, 0)}


def test_a_prompt_that_fits_is_unchanged() -> None:
    record = _record(_folders(40, 3))
    summaries, warning = _parts(record, [_SAFE, _DELETES, _UNKNOWN], "Add queue")
    body = intent_success_comment(record, plan_summaries=summaries, warning=warning)
    payload = json.dumps({
        "intent_id": record.intent_id, "confirm_token": record.token, "expires_at": record.expires_at,
        "pipeline": None, "step": None,
    })
    assert body == "\n".join([
        "## tf apply intent created", "", f"Pinned commit `{'a' * 40}`", "",
        f"Requested by {'l' * 39}.", "", *summaries, "", warning, "",
        "To proceed within 10 min: `tf apply confirm 0a1b2c3d`", "", f"```json\n{payload}\n```",
    ])


@pytest.mark.parametrize(("totals", "counts", "warned"), [
    ("1 to import, 1 to add, 0 to change, 1 to destroy", None, True),
    ("2 to import, 0 to add, 0 to change, 0 to destroy", None, False),
    ("many to import, 0 to add, 0 to change, 1 to destroy", "unknown", False),
])
def test_an_import_plan_shows_its_printed_totals(totals: str, counts: str | None, warned: bool) -> None:
    summary = intent_plan_summary(_record(["infra/a"]).folder_pins[0], "s3://sample/state", f"Plan: {totals}.\n")
    assert ("change counts unknown" in summary) is (counts == "unknown")
    assert (f"  - {totals}" in summary) is (counts is None)
    assert ("This plan deletes resources." in summary) is warned


def test_a_mixed_import_plan_keeps_its_exact_deletion_warning() -> None:
    plan = _REPLACES.replace("Plan: ", "  # a_b.old will be imported\n    resource \"a_b\" \"old\" {\n    }\n\nPlan: 1 to import, ")
    summary = intent_plan_summary(_record(["infra/a"]).folder_pins[0], "s3://sample/state", plan)
    assert "  - 1 to import, 10 to add, 0 to change, 20 to destroy" in summary
    assert "This plan deletes 10 resources and replaces 10 resources." in summary
