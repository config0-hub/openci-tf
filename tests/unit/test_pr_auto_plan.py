# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A PR event plans the folders its diff touches, with no comment."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from src.domain.formatters.artifacts import prominent_command_header
from src.services.render import handler as render_handler
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.fake_github import HEAD_SHA, PULL_UPDATED_AT, FakeGitHub
from tests.helpers.pull_request_flow import PullRequestFlow

_FOLDERS = ["infra/a", "infra/b", "infra/c", "infra/d", "infra/e"]
_PAT = "github_pat_testtoken"
_EARLIER, _LATER = "2026-12-30T00:00:00Z", "2026-12-30T00:01:00Z"  # Around PULL_UPDATED_AT.


@pytest.fixture(scope="module")
def definition() -> dict[str, Any]:
    return render_read_outer_definition()


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PullRequestFlow:
    github = FakeGitHub(monkeypatch, pat=_PAT)
    github.changed_files = [
        {"filename": "infra/b/main.tf", "status": "modified"},
        {"filename": "infra/e/main.tf", "status": "added"},
        {"filename": "README.md", "status": "modified"},
    ]
    flow = PullRequestFlow(monkeypatch, tmp_path, github, _PAT, _FOLDERS)
    flow.settings_row["auto_plan"] = True
    return flow


@pytest.mark.parametrize("action", ["opened", "synchronize"])
def test_pull_request_event_plans_only_the_changed_folders(
    flow: PullRequestFlow, definition: dict[str, Any], action: str
) -> None:
    status, answer = flow.pull_request(action)

    assert (status, answer["message"], answer["created"]) == (200, "Accepted", True)
    assert flow.github.comments == {}
    [execution] = flow.executions
    assert execution["webhook_info"]["requested_by"] == "alice"  # the sender of the signed event
    assert execution["webhook_info"]["request_source"] == "pull_request"
    assert flow.run_execution(definition) == "Done"
    assert flow.planned_folders() == [["infra/b", "infra/e"]]
    assert {item["action"] for item in flow.read_run.maps[0]} == {"plan"}
    folder_b, folder_e, summary = flow.github.bodies("pat-owner")
    assert "# plan of infra/b" in folder_b
    assert "# plan of infra/e" in folder_e
    assert "infra/b" in summary and "infra/e" in summary
    for body in (folder_b, folder_e, summary):
        assert "**Trigger:** Automatic plan of changed folders" in body
        assert "**Command:**" not in body
        assert "commands-run" not in body
        assert "infra/a" not in body
        assert HEAD_SHA[:7] in body


def test_a_new_push_replaces_the_previous_comments(flow: PullRequestFlow, definition: dict[str, Any]) -> None:
    flow.pull_request("opened")
    flow.run_execution(definition)
    before = set(flow.github.comments)

    flow.executions.clear()
    flow.read_run.rows.clear()
    flow.read_run.maps.clear()
    flow._runs.clear()
    flow.pull_request("synchronize", delivery="a1b2c3d4-e5f6-7890-abcd-ef1234567890")
    flow.run_execution(definition)

    assert len(flow.github.comments) == 3
    assert before.isdisjoint(flow.github.comments)


def test_a_diff_without_configured_folders_ends_cleanly(flow: PullRequestFlow, definition: dict[str, Any]) -> None:
    flow.github.changed_files = [{"filename": "README.md", "status": "modified"}]

    assert flow.pull_request("opened")[0] == 200

    assert flow.run_execution(definition) == "Done"
    assert flow.planned_folders() == []
    [body] = flow.github.bodies("pat-owner")
    assert "## Plan skipped" in body
    assert "no configured Terraform folders are affected" in body


def test_a_repeated_delivery_starts_one_run(flow: PullRequestFlow) -> None:
    first, second = flow.pull_request("opened"), flow.pull_request("opened")

    assert first[1]["run_id"] == second[1]["run_id"]
    assert second[1]["created"] is False
    assert len(flow.executions) == 1


@pytest.mark.parametrize("value", [None, False, "true"])
def test_only_an_explicit_true_enables_auto_plan(flow: PullRequestFlow, value: object) -> None:
    del flow.settings_row["auto_plan"]
    if value is not None:
        flow.settings_row["auto_plan"] = value

    assert flow.pull_request("opened") == (200, {"message": "Event ignored", "reason": "auto_plan_disabled"})

    assert flow.executions == []
    assert flow.github.calls == []


def test_comment_commands_work_with_auto_plan_off(flow: PullRequestFlow, definition: dict[str, Any]) -> None:
    flow.settings_row["auto_plan"] = False

    assert flow.comment("tf plan infra/c")[0] == 200

    assert flow.run_execution(definition) == "Done"
    assert flow.planned_folders() == [["infra/c"]]
    assert any("**Command:** `tf plan infra/c`" in body for body in flow.github.bodies("pat-owner"))


@pytest.mark.parametrize(
    ("options", "status"),
    [
        ({"signature": "sha256=bad"}, 401),
        ({"head_repo": "mallory/repo"}, 403),
        ({"sender": "mallory"}, 403),
        ({"delivery": "not-a-guid"}, 400),
    ],
)
def test_refused_events_start_nothing(flow: PullRequestFlow, options: dict[str, str], status: int) -> None:
    assert flow.pull_request("synchronize", **options)[0] == status
    assert flow.executions == []
    assert flow.github.comments == {}


@pytest.mark.parametrize(
    ("live", "reason"),
    [
        ({"state": "closed"}, "pull_request_not_open"),
        ({"merged": True}, "pull_request_not_open"),
        ({"head": {"sha": "b" * 40}, "updated_at": _LATER}, "pull_request_head_changed"),
    ],
)
def test_an_outdated_event_is_ignored_without_a_comment(
    flow: PullRequestFlow, live: dict[str, Any], reason: str
) -> None:
    flow.github.pull.update(live)

    assert flow.pull_request("synchronize") == (200, {"message": "Event ignored", "reason": reason})

    assert flow.executions == []
    assert flow.github.comments == {}


@pytest.mark.parametrize("read_at", [_EARLIER, PULL_UPDATED_AT, None])
def test_a_push_is_planned_when_github_still_shows_an_older_head(
    flow: PullRequestFlow, definition: dict[str, Any], read_at: str | None
) -> None:
    flow.github.pull.update(head={"sha": "b" * 40}, updated_at=read_at)

    assert flow.pull_request("synchronize")[1]["message"] == "Accepted"

    assert flow.executions[0]["webhook_info"]["commit_hash"] == HEAD_SHA
    flow.github.pull["head"] = {"sha": HEAD_SHA}
    assert flow.run_execution(definition) == "Done"
    assert flow.planned_folders() == [["infra/b", "infra/e"]]


def test_a_late_delivery_after_a_push_back_leaves_the_good_results(
    flow: PullRequestFlow, definition: dict[str, Any]
) -> None:
    """The head went from HEAD_SHA to another commit and back before this event arrived."""
    flow.github.pull["updated_at"] = _LATER
    flow.pull_request("synchronize", changes={"updated_at": _LATER}, delivery="a1b2c3d4-e5f6-7890-abcd-ef1234567890")
    flow.run_execution(definition)
    good = copy.deepcopy(flow.github.comments)
    assert len(good) == 3

    late = flow.pull_request("synchronize", sha="b" * 40)

    assert late == (200, {"message": "Event ignored", "reason": "pull_request_head_changed"})
    assert len(flow.executions) == 1
    assert flow.github.comments == good


def test_a_head_that_github_never_confirms_fails_visibly(
    flow: PullRequestFlow, definition: dict[str, Any]
) -> None:
    flow.github.pull["head"] = {"sha": "b" * 40}

    assert flow.pull_request("synchronize")[1]["message"] == "Accepted"

    assert flow.run_execution(definition) == "PipelineFailed"
    assert flow.planned_folders() == []
    assert flow.read_run.locks == {}
    [body] = flow.github.bodies("pat-owner")
    assert "openci-tf did not start any folder." in body
    assert HEAD_SHA[:7] in body


@pytest.mark.parametrize(
    "changes",
    [
        {"head": {"sha": "b" * 40, "repo": None}},
        {"head": {"repo": {"full_name": "org/repo"}}},
        {"head": None},
        {"base": {"repo": None}},
        {"url": None},
        {"number": None},
    ],
)
def test_an_incomplete_event_is_refused_and_never_takes_the_live_head(
    flow: PullRequestFlow, changes: dict[str, Any]
) -> None:
    assert flow.pull_request("synchronize", changes=changes) == (422, {"error": "Missing pull request head"})

    assert flow.executions == []
    assert flow.github.calls == []


def test_a_folder_name_in_decomposed_unicode_is_planned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, definition: dict[str, Any]
) -> None:
    github = FakeGitHub(monkeypatch, pat=_PAT)
    github.changed_files = [{"filename": "infra/cafe\u0301/main.tf", "status": "modified"}]
    flow = PullRequestFlow(monkeypatch, tmp_path, github, _PAT, ["infra", "infra/cafe\u0301"])
    flow.settings_row["auto_plan"] = True

    flow.pull_request("opened")

    assert flow.run_execution(definition) == "Done"
    assert flow.planned_folders() == [["infra/caf\u00e9"]]


def _linked_comments(flow: PullRequestFlow, summary: str) -> list[str]:
    """The bodies behind the summary's comment links. A dead link fails."""
    return [flow.github.comments[int(number)]["body"] for number in re.findall(r"#issuecomment-(\d+)", summary)]


def _push(flow: PullRequestFlow, definition: dict[str, Any], number: int, *folders: str) -> list[str]:
    """Deliver one push that changes ``folders`` and return the comments it leaves."""
    flow.github.changed_files = [{"filename": f"{folder}/main.tf", "status": "modified"} for folder in folders]
    for record in (flow.executions, flow.read_run.rows, flow.read_run.maps, flow._runs):
        record.clear()
    flow.pull_request("synchronize", delivery=f"a1b2c3d4-e5f6-7890-abcd-ef123456789{number}")
    assert flow.run_execution(definition) == "Done"
    return flow.github.bodies("pat-owner")


@pytest.fixture
def flow_with_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PullRequestFlow:
    flow = PullRequestFlow(monkeypatch, tmp_path, FakeGitHub(monkeypatch, pat=_PAT), _PAT, ["all", "infra/e"])
    flow.settings_row["auto_plan"] = True
    return flow


def test_a_folder_named_all_keeps_its_own_plan_comment(
    flow_with_all: PullRequestFlow, definition: dict[str, Any]
) -> None:
    [body] = _push(flow_with_all, definition, 0, "all")

    assert "# plan of all" in body
    assert body.endswith("<!-- comment_object_id: org/repo:::pr-7::plan:./all -->")


def test_a_folder_named_all_is_linked_from_the_summary(
    flow_with_all: PullRequestFlow, definition: dict[str, Any]
) -> None:
    plan_all, plan_e, summary = _push(flow_with_all, definition, 0, "all", "infra/e")

    assert "# plan of all" in plan_all
    assert "# plan of infra/e" in plan_e
    assert summary.endswith("<!-- comment_object_id: org/repo:::pr-7::plan:all -->")
    assert _linked_comments(flow_with_all, summary) == [plan_all, plan_e]


def test_pushes_replace_the_comments_of_a_folder_named_all(
    flow_with_all: PullRequestFlow, definition: dict[str, Any]
) -> None:
    _push(flow_with_all, definition, 0, "all", "infra/e")
    first = set(flow_with_all.github.comments)

    _, _, summary = _push(flow_with_all, definition, 1, "all", "infra/e")
    assert first.isdisjoint(flow_with_all.github.comments)
    assert len(_linked_comments(flow_with_all, summary)) == 2

    # Only the folder's own plan is renewed. The summary goes, and the other plan stays.
    plan_e, plan_all = _push(flow_with_all, definition, 2, "all")
    assert "# plan of infra/e" in plan_e
    assert "# plan of all" in plan_all


def test_unreadable_pull_request_reports_a_failed_delivery(flow: PullRequestFlow) -> None:
    flow.github.logins.clear()

    assert flow.pull_request("opened")[0] == 502
    assert flow.executions == []


def test_other_pull_request_actions_are_ignored(flow: PullRequestFlow) -> None:
    assert flow.pull_request("closed") == (200, {"message": "Event ignored"})
    assert flow.executions == []


def test_run_input_pins_the_event_head_and_carries_no_comment(flow: PullRequestFlow) -> None:
    flow.pull_request("opened")

    [execution] = flow.executions
    assert execution["webhook_info"]["commit_hash"] == HEAD_SHA
    assert execution["affected_flag"] is True
    assert execution["run_request"]["folder_mode"] == "affected"
    assert "comment" not in json.dumps(execution)


def test_header_keeps_the_command_label_for_comments() -> None:
    assert "**Command:** `tf plan infra/a`" in prominent_command_header(action="plan", folders=["infra/a"])


@pytest.mark.parametrize(
    ("action", "folder", "marker"),
    [
        ("plan", "all", "plan:./all"),
        ("plan_destroy", "all", "destroy:./all"),
        ("drift", "all", "drift:./all"),
        ("apply", "all", "apply:./all"),
        ("report", "all", "report:all"),  # Its summary is report-all:all.
        ("plan", "infra/all", "plan:infra/all"),
    ],
)
def test_only_a_folder_that_shares_the_summary_marker_gets_another(action: str, folder: str, marker: str) -> None:
    key = render_handler._folder_comment_key(action, folder)

    assert render_handler._managed_comment_marker("org/repo", 7, action, key).endswith(f"::{marker}")
