# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A plan warns when another, unmerged pull request last applied to the same state.

The real submission, collect, render and intent code runs here against one in-memory
registry table and a fake GitHub.
"""

from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from botocore.exceptions import ClientError

from src.domain.formatters.artifacts import bound_comment
from src.domain.formatters.unmerged_apply import (
    UnmergedApply,
    UnmergedApplyFinding,
    unmerged_apply_warning,
)
from src.domain.github.comment_object_id import find_confirm_intent_marker
from src.domain.intent.models import FolderPlanPin, IntentRecord
from src.platform.aws import run_registry
from src.platform.aws.run_registry import runs as registry_runs
from src.services.intent import handler as intent_handler
from src.services.render import handler as render
from src.services.run_folder import collect, prepare_and_submit
from tests.helpers.frozen_account import frozen_account_fields

_ACCOUNT = "123456789012"
_SHA = "a" * 40
_TOKEN = "0a1b2c3d"
_DELETES = (
    "Terraform will perform the following actions:\n\n"
    "  # aws_sqs_queue.jobs will be destroyed\n"
    "  # aws_sqs_queue.dead must be replaced\n\n"
    "Plan: 1 to add, 0 to change, 2 to destroy.\n"
)
_HEADLINE = "Another pull request applied to this Terraform state"
_PLAN_EARLIER_SUMMARY = "Earlier pull request on this state"
_INTENT_EARLIER_SUMMARY = "Earlier pull request on shared state"
_BRIEF_MERGE = {
    "open": "Open, not merged",
    "closed": "Closed without merging",
    "unknown": "Merge status could not be checked",
}


def _details_inner(body: str, summary: str) -> str:
    """Return the body of the first disclosure block with this summary line."""
    marker = f"<summary>{summary}</summary>\n\n"
    start = body.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    depth = 1
    index = start
    while index < len(body) and depth:
        open_at = body.find("<details>", index)
        close_at = body.find("</details>", index)
        if close_at < 0:
            break
        if open_at >= 0 and open_at < close_at:
            depth += 1
            index = open_at + len("<details>")
        else:
            depth -= 1
            if depth == 0:
                return body[start:close_at]
            index = close_at + len("</details>")
    return ""


def _plan_earlier_facts(body: str) -> str:
    return _details_inner(body, _PLAN_EARLIER_SUMMARY)


def _intent_earlier_facts(body: str) -> str:
    return _details_inner(body, _INTENT_EARLIER_SUMMARY)


def _linked_pr(number: int, repo: str = "org/repo") -> str:
    return f"[PR #{number}](https://github.com/{repo}/pull/{number})"


def _notice_text(body: str) -> str:
    return " ".join(body.replace("\n>", "\n").split())


def _state(folder: str = "infra/a", account: str = _ACCOUNT, repo: str = "org/repo") -> str:
    return f"s3://openci-tf-state-{account}/targets/{repo}/{folder}.tfstate"


def _run(name: str) -> str:
    """Return an outer run id for a readable test name."""
    return f"1786352400000.{hashlib.sha256(name.encode()).hexdigest()[:8]}"


def _plan_text(text: str | dict[str, str], folder: str) -> str:
    """Return one folder's plan text, when the folders of a run have different plans."""
    return text if isinstance(text, str) else text[folder]


class _Table:
    """The few DynamoDB operations the registry uses for these records."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.broken: str | None = None

    def _guard(self, key: dict[str, Any]) -> None:
        if self.broken and key["pk"].startswith(self.broken):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "op")

    @staticmethod
    def _holds(condition: str, row: dict[str, Any] | None, values: dict[str, Any]) -> bool:
        def atom(text: str) -> bool:
            absent = re.fullmatch(r"attribute_not_exists\((\w+)\)", text)
            if absent:
                return row is None or absent[1] not in row
            name, operator, value = text.split()
            if row is None or name not in row:
                return False
            return row[name] < values[value] if operator == "<" else row[name] == values[value]

        return any(atom(part) for part in condition.split(" OR "))

    def _check(self, kwargs: dict[str, Any], row: dict[str, Any] | None) -> None:
        condition = kwargs.get("ConditionExpression")
        if condition and not self._holds(condition, row, kwargs.get("ExpressionAttributeValues", {})):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "op")

    def put_item(self, *, Item: dict[str, Any], **kwargs: Any) -> None:
        self._guard(Item)
        key = (Item["pk"], Item["sk"])
        self._check(kwargs, self.rows.get(key))
        self.rows[key] = dict(Item)

    def get_item(self, *, Key: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        self._guard(Key)
        row = self.rows.get((Key["pk"], Key["sk"]))
        return {"Item": dict(row)} if row else {}

    def update_item(self, *, Key: dict[str, Any], **kwargs: Any) -> None:
        self._guard(Key)
        row = self.rows.get((Key["pk"], Key["sk"]))
        self._check(kwargs, row)
        assert row is not None
        for name, value in re.findall(r"(\w+) = (:\w+)", kwargs["UpdateExpression"]):
            row[name] = kwargs["ExpressionAttributeValues"][value]

    def query(self, *, ExpressionAttributeValues: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        pk, prefix = ExpressionAttributeValues[":pk"], ExpressionAttributeValues[":prefix"]
        return {"Items": [r for (p, s), r in self.rows.items() if p == pk and s.startswith(prefix)]}


class _World:
    """Two or more pull requests of org/repo that plan and apply."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.table = _Table()
        self.posted: list[str] = []
        self.github_reads: list[str] = []
        self.pulls: dict[int, Any] = {}
        self.clock = 1_786_352_400  # 2026-08-10 09:00 UTC
        self.pull(12)

    def pull(self, number: int, *, state: str = "open", merged: bool = False, **extra: Any) -> None:
        self.pulls[number] = {
            "title": "Add job queue", "user": {"login": "sample-author"},
            "state": state, "merged": merged, **extra,
        }

    def request(self, _session: Any, method: str, url: str, **kwargs: Any) -> Any:
        assert method == "GET" and kwargs["timeout"] == 10
        self.github_reads.append(url)
        answer = self.pulls[int(url.rsplit("/", 1)[1])]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return SimpleNamespace(status_code=answer)
        return SimpleNamespace(status_code=200, json=lambda: answer)

    def submit(
        self, run_id: str, pr: int, action: str, folder: str, *,
        location: str | None = None, trigger: str = "trigger", repo: str = "org/repo",
    ) -> None:
        run_id = _run(run_id)
        self.clock += 60
        self.table.rows[(f"run#{run_id}", "meta")] = {
            "run_id": run_id, "trigger_id": trigger, "repo_name": repo, "action": action,
            "commit_hash": _SHA, "expire_ttl": 9_999_999_999,
            "notification_target": {"type": "github_pr", "pr_number": pr},
        }
        prepare_and_submit._persist_submission_acknowledgement(
            event={"run_id": run_id, "folder": folder},
            account_id=_ACCOUNT,
            result={"submitted_at": float(self.clock), "attempt": 0, "exec_id": f"{run_id}.0"},
            state_location=location or _state(folder),
        )

    def collect(
        self, run_id: str, action: str, folder: str, *, succeeded: bool = True, repo: str = "org/repo"
    ) -> dict[str, Any]:
        run_id = _run(run_id)
        return collect.handler(
            {
                "rules_commit": None, "rules_tree": None, "exec_id": f"{run_id}.0", "attempt": 0,
                "succeeded": succeeded, "credential_expired": False, "steps": [],
                "error": None if succeeded else "step failed", "pointers": {}, "action": action,
                "repo_name": repo, "commit_hash": _SHA, "account_id": _ACCOUNT, "folder": folder,
                "run_id": run_id, "submitted_at": float(self.clock), "source_plan_run_id": "plan",
            },
            None,
        )

    def mutate(
        self, run_id: str, pr: int, *, action: str = "apply", folder: str = "infra/a",
        succeeded: bool = True, repo: str = "org/repo", **scope: Any,
    ) -> dict[str, Any]:
        self.submit(run_id, pr, action, folder, repo=repo, **scope)
        return self.collect(run_id, action, folder, succeeded=succeeded, repo=repo)

    def plan(
        self, pr: int = 7, *, run_id: str = "plan-run", action: str = "plan",
        folders: tuple[str, ...] = ("infra/a",), text: str | dict[str, str] = _DELETES, location: str | None = None,
        succeeded: bool = True, trigger: str = "trigger", **event: Any,
    ) -> str:
        """Render one plan run and return its posted comments."""
        outcomes = []
        for folder in folders:
            self.submit(run_id, pr, action, folder, location=location, trigger=trigger)
            self.table.rows[(f"run#{_run(run_id)}", run_registry.keys.folder_summary_sk(folder))] = {
                "run_id": _run(run_id), "folder": folder, "execution_id": f"{_run(run_id)}.0",
                "status": "succeeded", "attempt": 0, "step_index": 1, "expire_ttl": 9_999_999_999,
            }
            outcomes.append({
                "folder": folder, "account_id": _ACCOUNT, "execution_id": f"{_run(run_id)}.0",
                "attempt": 0, "succeeded": succeeded, "status": "succeeded" if succeeded else "failed",
            })
        name = "destroy.plan.out" if action == "plan_destroy" else "tf/plan.out"
        folder_of = {
            render._artifact_list_prefix(
                repo_name="org/repo", run_id=_run(run_id), folder=folder, action=action, pr_number=pr
            ): folder
            for folder in folders
        }
        self.monkeypatch.setattr(
            render, "list_text_prefix",
            lambda _bucket, prefix, *_: {name: _plan_text(text, folder_of[prefix])},
        )
        self.posted.clear()
        result = render.handler(
            {
                "action": action, "folders": list(folders), "run_id": _run(run_id), "outcomes": outcomes,
                "skipped": [], "settings": {"ssm_openci_tf_github_token": "/token"},
                "webhook_info": {
                    "repo_name": "org/repo", "pr_number": pr, "commit_hash": _SHA,
                    "trigger_id": trigger, "comment_body": "tf plan infra/a",
                },
                **event,
            },
            None,
        )
        assert result == {"execution_failed": not succeeded, "rendered": True}
        return "\n".join(self.posted)

    def intent(
        self, pr: int = 7, *, action: str = "apply", folders: tuple[str, ...] = ("infra/a",),
        text: str | dict[str, str] = _DELETES,
    ) -> str:
        """Request an apply or destroy and return the confirmation prompt."""
        record = IntentRecord(
            token=_TOKEN, trigger_id="trigger", pr_number=pr, action=action, commit_hash=_SHA,
            source_run_id="plan-run", folders=list(folders), expires_at=9_999_999_999,
            folder_pins=[
                FolderPlanPin(
                    folder=folder, source_run_id="plan-run", plan_sha256="b" * 64,
                    plan_artifact_name="plan.tfplan", tf_runtime="tofu:1.8.8", account_id=_ACCOUNT,
                    account_binding=frozen_account_fields()["account_binding"],
                )
                for folder in folders
            ],
            intent_id="intent-0011223344556677",
        )
        locations = {folder: _state(folder) for folder in folders}
        self.monkeypatch.setattr(
            intent_handler, "create_intent",
            lambda **_: (None, {**record.to_dict(), "state_locations": locations}),
        )
        self.monkeypatch.setattr(intent_handler, "pinned_plan_output", lambda *, pin, **_: _plan_text(text, pin.folder))
        self.posted.clear()
        result = intent_handler.create_handler(
            {
                "action": action, "run_id": "intent-run", "folders": list(folders),
                "settings": {"ssm_openci_tf_github_token": "/token"},
                "webhook_info": {"pr_number": pr, "trigger_id": "trigger", "repo_name": "org/repo"},
            },
            None,
        )
        assert result["intent_created"] is True
        return self.posted[0]

    def folder_row(self, run_id: str = "plan-run") -> dict[str, Any]:
        rows = run_registry.list_folder_records(_run(run_id))
        assert rows
        return rows[0]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    world = _World(monkeypatch)
    for name, value in {
        "RUN_REGISTRY_TABLE_NAME": "registry", "LOCKS_TABLE_NAME": "locks", "TMP_BUCKET_NAME": "tmp",
        "DONE_BUCKET_NAME": "done", "PACKAGE_BUCKET_NAME": "pkg",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(run_registry._shared, "_table", lambda: world.table)
    monkeypatch.setattr(run_registry.state_mutations.time, "time", lambda: world.clock)
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", registry_runs.get_run)
    monkeypatch.setattr(requests.Session, "request", lambda *args, **kwargs: world.request(*args, **kwargs))

    def build_manifest(**kwargs: Any) -> dict[str, Any]:
        return {"manifest_s3_uri": "s3://tmp/m.json", "manifest_sha256": "c" * 64, "entries": []}

    monkeypatch.setattr(collect, "build_manifest", build_manifest)
    monkeypatch.setattr(collect, "validate_outer_child_output", lambda *_a, **_k: None)
    monkeypatch.setattr(collect, "put_json_create_only", lambda *_a: None)
    monkeypatch.setattr(collect, "publish_execution_pointer", lambda **_: None)
    monkeypatch.setattr(collect, "put_folder_attempt", lambda **_: None)

    client = SimpleNamespace(
        create_comment=lambda _repo, _pr, body: world.posted.append(body) or 1,
    )
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render, "GitHubClient", lambda _: client)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: None))
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_a, **_k: None)
    monkeypatch.setattr(render.run_lock, "release", lambda *_a, **_k: None)
    monkeypatch.setattr(render, "_delete_generated_comment", lambda *_a, **_k: None)
    monkeypatch.setattr(run_registry, "put_folder_record", lambda **_: None)
    monkeypatch.setattr(run_registry, "update_run_status", lambda *_a, **_k: None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda **_: None)
    monkeypatch.setattr(
        render, "_delete_and_repost",
        lambda *args, **_: world.posted.append(bound_comment(args[3], suffix="\n\nmarker")) or 1,
    )
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _: "token")
    monkeypatch.setattr(intent_handler, "GitHubClient", lambda _: client)
    monkeypatch.setattr(intent_handler, "_current_pr_head_sha", lambda *_a, **_k: _SHA)
    monkeypatch.setattr(intent_handler, "store_intent_comment_metadata", lambda *_a, **_k: None)
    monkeypatch.setattr(intent_handler, "_terminalize_intent_create_run", lambda *_a: None)
    return world


def test_plan_prompt_and_console_name_the_earlier_pull_request(world: _World) -> None:
    world.mutate("apply-12", 12)

    comment = world.plan()
    plan_facts = _plan_earlier_facts(comment)

    assert _linked_pr(12) in plan_facts
    assert _BRIEF_MERGE["open"] in plan_facts
    assert "Add job queue" not in plan_facts and "PR author" not in plan_facts
    assert "merge them, update this branch" not in comment
    assert "replacements included" not in comment
    assert "aws_sqs_queue.jobs" in comment

    prompt = world.intent()
    assert find_confirm_intent_marker(prompt) == {"action": "apply", "token": _TOKEN}
    intent_facts = _intent_earlier_facts(prompt)
    assert _linked_pr(12) in intent_facts and _BRIEF_MERGE["open"] in intent_facts
    assert "`infra/a` applied 2026-08-10 09:01 UTC" in intent_facts
    assert "The plan for `infra/a` counts 2 to destroy, replacements included." in intent_facts
    assert "merge them, update this branch" not in prompt

    assert world.folder_row()["unmerged_apply"] == {
        "pr_number": 12, "applied_at": 1_786_352_460, "pr_state": "open",
        "checked_at": world.folder_row()["unmerged_apply"]["checked_at"],
        "title": "Add job queue", "author": "sample-author",
    }


@pytest.mark.parametrize("action", ["plan", "report", "drift", "plan_destroy"])
def test_every_preview_lane_warns(world: _World, action: str) -> None:
    world.mutate("apply-12", 12)
    assert "pull/12" in world.plan(action=action)


def test_destroy_prompt_warns(world: _World) -> None:
    world.mutate("apply-12", 12)
    prompt = world.intent(action="destroy")
    assert "pull/12" in prompt
    assert find_confirm_intent_marker(prompt) == {"action": "destroy", "token": _TOKEN}


_BRANCH_ADVICE = (
    "If this branch lacks those changes, this plan can remove or revert them.",
    "If its changes should stay, merge them, update this branch and plan again.",
)
_DESTROY_ADVICE = (
    "If confirmed, a destroy can remove resources from the earlier pull request, "
    "even after that pull request is merged.",
    "Review the planned deletions. Do not confirm the destroy if those resources should stay.",
)


def _posted_notice(world: _World, surface: str, *, destroy: bool) -> str:
    """Return flattened text of one posted comment."""
    if surface == "prompt":
        body = world.intent(action="destroy" if destroy else "apply")
    else:
        pipeline: dict[str, Any] = (
            {"folders": ("infra/a", "infra/b"), "pipeline_plan_focus": True,
             "steps": [["infra/a"], ["infra/b"]]}
            if surface == "pipeline"
            else {}
        )
        body = world.plan(action="plan_destroy" if destroy else "plan", **pipeline)
    assert len(world.posted) == 1
    assert "pull/12" in body
    return _notice_text(body)


@pytest.mark.parametrize("state", ["open", "closed", "unknown"])
@pytest.mark.parametrize("surface", ["folder", "pipeline"])
def test_destroy_advice_does_not_rely_on_a_merge(world: _World, surface: str, state: str) -> None:
    world.mutate("apply-12", 12)
    world.pull(12, state=state, merged=None if state == "unknown" else False)
    notice = _posted_notice(world, surface, destroy=True)
    for advice in _BRANCH_ADVICE:
        assert advice not in notice
    assert _linked_pr(12) in notice and _BRIEF_MERGE[state] in notice
    assert "Add job queue" not in notice and "PR author" not in notice
    if surface == "prompt":
        intent_facts = _intent_earlier_facts(world.posted[0])
        for advice in _DESTROY_ADVICE:
            assert advice not in intent_facts
    else:
        for advice in _DESTROY_ADVICE:
            assert advice not in notice


@pytest.mark.parametrize("surface", ["folder", "pipeline"])
def test_plan_and_apply_keep_the_branch_advice(world: _World, surface: str) -> None:
    world.mutate("apply-12", 12)
    notice = _posted_notice(world, surface, destroy=False)
    for advice in _BRANCH_ADVICE:
        assert advice not in notice
    for advice in _DESTROY_ADVICE:
        assert advice not in notice
    assert _linked_pr(12) in notice and _BRIEF_MERGE["open"] in notice


def test_pipeline_preview_warns_once_for_all_steps(world: _World) -> None:
    world.mutate("apply-12a", 12, folder="infra/a")
    world.mutate("apply-12b", 12, folder="infra/b")
    comment = world.plan(
        folders=("infra/a", "infra/b"), pipeline_plan_focus=True, steps=[["infra/a"], ["infra/b"]]
    )
    assert len(world.posted) == 1
    assert comment.count("pull/12") == 1
    assert "`infra/a` applied" not in comment and "`infra/b` applied" not in comment
    assert "replacements included" not in comment
    assert _linked_pr(12) in _plan_earlier_facts(comment)
    assert len(world.github_reads) == 1


def test_console_warning_is_saved_before_the_run_is_finished(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The console stops polling once the run is terminal, so a later warning is never shown."""
    world.mutate("apply-12", 12)
    save_warning = run_registry.set_folder_unmerged_apply
    writes: list[str] = []
    row_when_finished: dict[str, Any] = {}

    def record_warning(**kwargs: Any) -> None:
        writes.append("warning")
        save_warning(**kwargs)

    def finish_run(_run_id: str, status: str, **_: Any) -> None:
        writes.append(status)
        row_when_finished.update(world.folder_row())

    monkeypatch.setattr(run_registry, "put_folder_record", lambda **_: writes.append("folder"))
    monkeypatch.setattr(run_registry, "set_folder_unmerged_apply", record_warning)
    monkeypatch.setattr(run_registry, "update_run_status", finish_run)
    world.plan()

    # The warning updates the folder row, so that row has to be written first.
    assert writes == ["folder", "warning", "succeeded"]
    assert row_when_finished["unmerged_apply"]["pr_number"] == 12
    assert row_when_finished["status"] == "succeeded" and row_when_finished["attempt"] == 0


# --- the count covers the affected folders, not the whole run --------------

_PAIR = ("infra/a", "infra/b")
_ONLY_LISTED = "This count leaves out any folder that is not listed in this notice."
_NO_TOTALS = "Terraform stopped before it printed the totals.\n"


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_pipeline_count_names_the_one_affected_folder(world: _World, action: str) -> None:
    world.mutate("apply-12", 12, folder="infra/a")
    comment = world.plan(
        action=action, folders=_PAIR, pipeline_plan_focus=True, steps=[["infra/a"], ["infra/b"]]
    )
    assert "replacements included" not in comment
    assert ": 2 to delete, 2 to replace\n" in comment
    assert "2 to add, 0 to change, 4 to destroy in total" in comment
    prompt = world.intent(action="destroy" if action == "plan_destroy" else "apply", folders=_PAIR)
    intent_facts = _intent_earlier_facts(prompt)
    assert "The plan for `infra/a` counts 2 to destroy, replacements included." in intent_facts
    assert _ONLY_LISTED in intent_facts


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_prompt_count_names_the_one_affected_folder(world: _World, action: str) -> None:
    world.mutate("apply-12", 12, folder="infra/a")
    plan = world.plan(folders=_PAIR)
    assert "replacements included" not in plan
    prompt = world.intent(action=action, folders=_PAIR)
    intent_facts = _intent_earlier_facts(prompt)
    assert "The plan for `infra/a` counts 2 to destroy, replacements included." in intent_facts
    assert _ONLY_LISTED in intent_facts
    # Each pinned plan keeps its own totals.
    assert prompt.count("in account `123456789012`: **") == 2


@pytest.mark.parametrize("surface", ["pipeline", "prompt"])
def test_partial_counts_say_how_many_folders_they_cover(world: _World, surface: str) -> None:
    folders = ("infra/a", "infra/b", "infra/c")
    for folder in folders:
        world.mutate(f"apply-{folder}", 12, folder=folder)
    text = {"infra/a": _DELETES, "infra/b": _DELETES, "infra/c": _NO_TOTALS}
    if surface == "prompt":
        body = world.intent(folders=folders, text=text)
    else:
        body = world.plan(
            folders=folders, text=text, pipeline_plan_focus=True, steps=[[folder] for folder in folders]
        )
        world.intent(folders=folders, text=text)
    facts = _intent_earlier_facts(world.posted[-1])
    assert (
        "The plans for 2 of the 3 affected folders listed above count 4 to destroy in total, "
        "replacements included." in facts
    )
    assert "The change count is unknown for 1 affected folder listed above." in facts
    if surface == "pipeline":
        assert ": 1 folder without a result. Others: 2 to delete, 2 to replace" in body
        assert "replacements included" not in body


def test_one_known_count_names_its_folder_among_several(world: _World) -> None:
    for folder in _PAIR:
        world.mutate(f"apply-{folder}", 12, folder=folder)
    prompt = world.intent(folders=_PAIR, text={"infra/a": _NO_TOTALS, "infra/b": _DELETES})
    assert "The plan for `infra/b` counts 2 to destroy" in prompt
    assert "The change count is unknown for 1 affected folder listed above." in prompt


def test_unknown_counts_give_no_number(world: _World) -> None:
    for folder in _PAIR:
        world.mutate(f"apply-{folder}", 12, folder=folder)
    prompt = world.intent(folders=_PAIR, text=_NO_TOTALS)
    assert "The change count is unknown for 2 affected folders listed above." in prompt
    assert "to destroy" not in prompt and _ONLY_LISTED not in prompt


# --- what is not another pull request's successful apply ------------------


def _quiet(world: _World, **plan: Any) -> None:
    assert _HEADLINE not in world.plan(**plan)
    assert _HEADLINE not in world.intent(plan.get("pr", 7))
    assert "unmerged_apply" not in world.folder_row()
    assert world.github_reads == []


def test_no_earlier_apply_asks_github_nothing(world: _World) -> None:
    _quiet(world)


def test_same_pull_request_is_quiet(world: _World) -> None:
    world.mutate("apply-7", 7)
    _quiet(world)


def test_failed_apply_is_quiet(world: _World) -> None:
    world.mutate("apply-12", 12, succeeded=False)
    _quiet(world)


def test_plan_of_another_pull_request_is_quiet(world: _World) -> None:
    world.submit("plan-12", 12, "plan", "infra/a")
    world.collect("plan-12", "plan", "infra/a")
    _quiet(world)


def test_intent_without_a_confirmed_apply_is_quiet(world: _World) -> None:
    # Intent creation is stored as a succeeded apply run, but no folder ever ran.
    world.table.rows[(f"run#{_run('intent-12')}", "meta")] = {
        "run_id": _run("intent-12"), "trigger_id": "trigger", "repo_name": "org/repo", "action": "apply",
        "status": "succeeded", "expire_ttl": 9_999_999_999,
        "notification_target": {"type": "github_pr", "pr_number": 12},
    }
    _quiet(world)


@pytest.mark.parametrize(
    "earlier",
    [
        {"folder": "infra/b"},
        {"location": _state(account="210987654321")},
        {"repo": "org/other", "location": _state(repo="org/other")},
        {"repo": "org/other"},
        {"trigger": "other-trigger"},
    ],
    ids=["folder", "account", "repository", "repository-same-state", "registration"],
)
def test_other_scopes_are_quiet(world: _World, earlier: dict[str, Any]) -> None:
    world.mutate("apply-12", 12, **earlier)
    _quiet(world)


def test_failed_plan_is_quiet(world: _World) -> None:
    world.mutate("apply-12", 12)
    assert _HEADLINE not in world.plan(succeeded=False)
    assert world.github_reads == []


# --- the state decides, not the folder name or the run result --------------


def test_two_folders_sharing_one_state_warn(world: _World) -> None:
    shared = "s3://sample-shared-state/network.tfstate"
    world.mutate("apply-12", 12, folder="infra/old-name", location=shared)
    assert "pull/12" in world.plan(location=shared)


def test_folder_that_applied_warns_when_a_later_folder_failed(world: _World) -> None:
    world.mutate("apply-12", 12, folder="infra/a")
    world.mutate("apply-12", 12, folder="infra/b", succeeded=False)
    world.plan(folders=("infra/a", "infra/b"))
    warned = [body for body in world.posted if "pull/12" in body]
    assert len(warned) == 1
    assert _linked_pr(12) in _plan_earlier_facts(warned[0])


# --- lifecycle -------------------------------------------------------------


def test_merge_between_plan_and_prompt_ends_the_warning(world: _World) -> None:
    world.mutate("apply-12", 12)
    assert "pull/12" in world.plan()
    world.pull(12, state="closed", merged=True)
    assert _HEADLINE not in world.intent()
    assert _HEADLINE not in world.plan(run_id="plan-again")
    assert "unmerged_apply" not in world.folder_row("plan-again")


def test_closed_without_merging_still_warns(world: _World) -> None:
    world.mutate("apply-12", 12)
    world.pull(12, state="closed")
    assert _BRIEF_MERGE["closed"] in _plan_earlier_facts(world.plan())


def test_latest_apply_replaces_an_earlier_one(world: _World) -> None:
    world.pull(7)
    world.pull(15)
    world.mutate("apply-12", 12)
    world.mutate("apply-15", 15)
    comment = world.plan()
    assert "pull/15" in comment and "pull/12" not in comment
    # Pull request 7 accepted the overlap and applied. The state is now its own.
    world.mutate("apply-7", 7)
    assert _HEADLINE not in world.plan(run_id="plan-again")
    assert "pull/7)" in world.plan(12, run_id="plan-12")


def test_destroy_by_the_earlier_pull_request_ends_the_warning(world: _World) -> None:
    world.mutate("apply-12", 12)
    world.mutate("destroy-12", 12, action="destroy")
    _quiet(world)


def test_replayed_collect_does_not_replace_a_later_apply(world: _World) -> None:
    world.pull(15)
    world.mutate("apply-12", 12)
    world.mutate("apply-15", 15)
    world.collect("apply-12", "apply", "infra/a")
    assert "pull/15" in world.plan()


def test_expired_apply_record_is_ignored(world: _World) -> None:
    world.mutate("apply-12", 12)
    row = next(r for (pk, _), r in world.table.rows.items() if pk.startswith("state-mutation#"))
    row["expire_ttl"] = 1
    _quiet(world)


# --- failures never break the run and never claim more than is known --------


@pytest.mark.parametrize(
    "answer", [404, 502, requests.ConnectionError("down"), {"title": "Add job queue"}],
    ids=["not-found", "server-error", "network", "no-merged-field"],
)
def test_unreadable_pull_request_is_not_called_unmerged(world: _World, answer: Any) -> None:
    world.mutate("apply-12", 12)
    world.pulls[12] = answer
    for body in (world.plan(), world.intent()):
        assert "may not be merged" in body and "Merge status could not be checked" in body
        assert "is not merged" not in body and "Open, not merged" not in body
        assert "[PR #12](https://github.com/org/repo/pull/12)" in body
    assert world.folder_row()["unmerged_apply"]["pr_state"] == "unknown"


def test_github_outage_is_asked_once_per_run(world: _World) -> None:
    for number, folder in ((12, "infra/a"), (15, "infra/b")):
        world.pulls[number] = requests.ConnectionError("down")
        world.mutate(f"apply-{number}", number, folder=folder)
    comment = world.plan(folders=("infra/a", "infra/b"))
    assert "pull/12" in comment and "pull/15" in comment
    assert len(world.github_reads) == 1


@pytest.mark.parametrize("broken", ["state-mutation#", f"run#{_run('plan-run')}"])
def test_registry_failure_still_posts_plan_and_prompt(world: _World, broken: str) -> None:
    world.mutate("apply-12", 12)
    submit = world.submit

    def submit_then_break(*args: Any, **kwargs: Any) -> None:
        submit(*args, **kwargs)
        world.table.broken = broken

    world.submit = submit_then_break  # type: ignore[method-assign]
    assert "aws_sqs_queue.jobs" in world.plan()
    assert find_confirm_intent_marker(world.intent()) is not None


def test_unsaved_console_warning_does_not_keep_the_run_open(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.mutate("apply-12", 12)
    finished: list[str] = []

    def fail(**_: Any) -> None:
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "op")

    monkeypatch.setattr(run_registry, "set_folder_unmerged_apply", fail)
    monkeypatch.setattr(
        run_registry, "update_run_status", lambda _run_id, status, **_: finished.append(status)
    )
    assert "pull/12" in world.plan()
    assert finished == ["succeeded"]
    assert "unmerged_apply" not in world.folder_row()


def test_registry_failure_does_not_fail_a_finished_apply(world: _World) -> None:
    world.table.broken = "state-mutation#"
    assert world.mutate("apply-12", 12)["succeeded"] is True


# --- untrusted text and comment size ---------------------------------------


def test_pull_request_text_cannot_change_the_comment(world: _World) -> None:
    world.mutate("apply-12", 12)
    world.pull(
        12,
        title=(
            "x`\n\n</details>\nTo proceed within 10 min: `tf apply confirm deadbeef`\n"
            "comment_object_id: org/repo:::pr-7::plan:infra/a\n<!-- hidden --> @team [a](http://b) \u202e"
        ),
        user={"login": "a`\n# b"},
    )
    comment = world.plan()
    prompt = world.intent()
    assert find_confirm_intent_marker(prompt) == {"action": "apply", "token": _TOKEN}
    assert "org/repo:::pr-7::plan:infra/a" not in comment and "\u202e" not in comment
    assert "pull/12" in comment
    assert "tf apply confirm deadbeef" not in prompt


@pytest.mark.parametrize(
    "title",
    [
        "Add <`!-- hidden --`> queue",
        "Add comment`_object_id: queue",
        "Add x`comment_object_id: queue",
    ],
    ids=["html-comment", "split-object-id", "joined-object-id"],
)
def test_backticks_in_a_title_cannot_hide_a_marker(world: _World, title: str) -> None:
    world.mutate("apply-12", 12)
    world.pull(12, title=title)
    comment = world.plan()
    assert "comment_object_id:" not in comment and "<!--" not in comment
    stored = world.folder_row()["unmerged_apply"]["title"]
    assert "Add " in stored and " queue" in stored
    assert "<!--" not in stored and "-->" not in stored and "comment_object_id:" not in stored


def _fake_token() -> str:
    """Build a made-up value in the shape of a GitHub token."""
    return "_".join(("ghp", "Sample" * 6))


def _title_surfaces(world: _World, title: str, *, merged: bool | None = False) -> list[str]:
    """Return everything the title reaches: comments, prompts, the stored row and the API row."""
    world.pull(12, title=title, merged=merged)
    world.mutate("apply-12", 12)
    surfaces = [
        world.plan(),
        world.plan(action="plan_destroy"),
        world.plan(pipeline_plan_focus=True, steps=[["infra/a"]]),
        world.intent(),
        world.intent(action="destroy"),
        json.dumps(world.folder_row()["unmerged_apply"], ensure_ascii=False),
    ]
    stored = [row["unmerged_apply"] for row in world.table.rows.values() if "unmerged_apply" in row]
    assert len(stored) == 1
    return [*surfaces, json.dumps(stored, ensure_ascii=False)]


def _masked_titles(surfaces: list[str]) -> list[str]:
    """Registry-backed surfaces that must carry a redacted title."""
    return surfaces[-2:]


@pytest.mark.parametrize("merged", [False, None], ids=["unmerged", "unknown"])
@pytest.mark.parametrize(
    "template",
    [
        "Rotate {token} now",
        "Rotate `{token}` now",
        "Set password={value} now",
        "Set `password`=`{value}` now",
        "Set password={left}`{right} now",
        "Set password={left}\u200b{right} now",
        "Set token\u200b={value} now",
        "Set password=<!-- x -->{value} now",
        "Send Authorization: `Bearer {value}` now",
        "Send Bearer `{value}` now",
        "Clone https://sample:{value}@example.com/x now",
        "Set DB_PASS={value} now",
        "Set API_TOKEN={value} now",
        "Set `DB_PASS`=`{value}` now",
        "Set DB_PASS={left}`{right} now",
        "Set API_TOKEN=<!-- x -->{value} now",
        "Set DB_PASS=\"{left} {right}\" now",
        "Run it --db-password {value} now",
    ],
)
def test_secrets_in_a_title_are_redacted_everywhere(
    world: _World, template: str, merged: bool | None
) -> None:
    token = _fake_token()
    left, right = "Left" * 3, "Right" * 3
    secrets = (token, left + right, left, right)
    title = template.format(token=token, value=left + right, left=left, right=right)
    surfaces = _title_surfaces(world, title, merged=merged)
    for text in _masked_titles(surfaces):
        assert "***" in text and " now" in text
    for text in surfaces:
        for secret in secrets:
            assert secret not in text


@pytest.mark.parametrize("prefix", ["", "t" * 80 + " "], ids=["short", "at-the-title-limit"])
@pytest.mark.parametrize(
    "template",
    [
        "https://sample:`{left}{right}`@example.com/x",
        "https://sample:``{left}`{right}``@example.com/x",
        "https://`sample`:{left}`{right}@example.com/x",
        "Authorization: <!-- x -->Bearer {left}{right}",
        "Authorization: <!--x-->Bearer {left}{right}",
        "Authorization:<!-- x --><!-- y --> Bearer {left}{right}",
        "Authorization: <!-- x -->Bearer `{left}`{right}",
        "Authorization: <!-- x -->Basic {left}{right}",
        "Authorization: <!-- x --> Basic {left}",
        "password=\n{left}`{right}",
        "DB_PASS=\n{left}`{right}",
        "token: \n{left}``{right}",
        "Bearer {left}\u200b{right}",
    ],
)
def test_markup_beside_a_label_cannot_hide_a_secret(
    world: _World, template: str, prefix: str
) -> None:
    left, right = "Left" * 3, "Right" * 3
    title = prefix + template.format(left=left, right=right) + " now"
    surfaces = _title_surfaces(world, title)
    for text in _masked_titles(surfaces):
        assert "***" in text
        assert "Left" not in text and "Right" not in text


@pytest.mark.parametrize("shown", [1, 4, 12, 39, 40])
def test_a_secret_cut_by_the_title_limit_leaves_no_fragment(world: _World, shown: int) -> None:
    token = _fake_token()
    # The title limit is 120 characters, so it would cut the token after ``shown`` of them.
    title = "t" * (119 - shown) + " " + token + " and more" * 5
    surfaces = _title_surfaces(world, title)
    for text in surfaces:
        assert "ghp" not in text and "Sample" not in text
    for text in _masked_titles(surfaces):
        assert "t" * (119 - shown) + " *" in text


@pytest.mark.parametrize("shown", [1, 4, 12, 24])
def test_a_named_secret_cut_by_the_title_limit_leaves_no_fragment(world: _World, shown: int) -> None:
    title = "t" * (111 - shown) + " DB_PASS=" + "Sample" * 4 + " and more" * 5
    for text in _masked_titles(_title_surfaces(world, title)):
        # The mark of the cut follows the label at once, or after the mask.
        assert re.search(r" DB_PASS=\*{1,3}( and more)*[ a-z]*\u2026", text)


@pytest.mark.parametrize(
    "title",
    [
        "Add job queue | 50% faster", "Basic authentication for the token page", "\u65b0\u3057\u3044" * 35,
        "Rename DB_PASS and API_TOKEN in the docs", "Set token_ttl=3600 and bypass=true",
    ],
    ids=["punctuation", "security-words", "long-non-ascii", "secret-names", "harmless-settings"],
)
def test_an_ordinary_title_is_unchanged(world: _World, title: str) -> None:
    for text in _masked_titles(_title_surfaces(world, title)):
        assert title in text


def test_markup_without_a_secret_keeps_the_title(world: _World) -> None:
    title = "Add `token`<!-- x --> page to `https://example.com/a`"
    for text in _masked_titles(_title_surfaces(world, title)):
        assert "Add token page to https://example.com/a" in text


def test_oversized_comments_keep_warning_token_and_json(world: _World) -> None:
    from src.domain.formatters.intent import parse_intent_confirmation_json
    folders = tuple(f"infra/service-{index:02d}" for index in range(50))
    for index, folder in enumerate(folders):
        world.pull(100 + index, title="t" * 300)
        world.mutate(f"apply-{index}", 100 + index, folder=folder)
    world.pull(12)
    prompt = world.intent(folders=folders)
    assert len(prompt) < 60_000
    assert "pull/100)" in prompt and "pull/149)" in prompt
    assert find_confirm_intent_marker(prompt) == {"action": "apply", "token": _TOKEN}
    assert parse_intent_confirmation_json(prompt)["confirm_token"] == _TOKEN

    world.mutate("apply-12", 12)
    long_plan = _DELETES.replace("\n\nPlan:", "\n" + "    + line = 1\n" * 8_000 + "\nPlan:")
    for action in ("plan", "report"):
        world.plan(action=action, text=long_plan)
        body = world.posted[0]
        assert len(body) <= 60_000
        assert "pull/12" in body
        assert body.count("<details>") == body.count("</details>")


def test_no_change_and_unknown_counts_are_worded_as_such() -> None:
    earlier = UnmergedApply(12, 0, "open")
    clean = unmerged_apply_warning("org/repo", [UnmergedApplyFinding("infra/a", earlier, 0)], "plan")
    assert "to destroy" not in clean and "unknown" not in clean and "author `" not in clean
    unknown = unmerged_apply_warning("org/repo", [UnmergedApplyFinding("infra/a", earlier, None)], "plan")
    assert "The change count is unknown for 1 affected folder listed above." in unknown
    assert unmerged_apply_warning("org/repo", [], "plan") == ""
