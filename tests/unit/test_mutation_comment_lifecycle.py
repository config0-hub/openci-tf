# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One comment per apply or destroy run: the prompt, then the progress, then the result."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from src.domain.formatters.artifacts import pipeline_mutation_aggregate_comment
from src.domain.formatters.comment_bounds import _MAX_COMMENT_CHARS
from src.domain.formatters.intent import folder_review, intent_success_comment
from src.domain.github.comment_object_id import (
    classify_comment_body,
    find_confirm_intent_marker,
    find_mutation_run_marker,
)
from src.domain.intent.models import FolderPlanPin, IntentGateFailure, IntentRecord
from src.platform.aws import run_registry
from src.platform.github.client import GitHubClient
from src.services.intent import handler as intent_handler
from src.services.mutation_comment import MutationComment
from src.services.render import handler as render
from src.services.run_folder import publish_mutation_progress
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub, http_response

_PAT = "sample-clone-token"
_BOT = "pat-owner"
_RUN = "1787000000000.abc12345"
_OTHER_RUN = "1787000000001.abc12346"
_ACCOUNT = "123456789012"
_TOKEN = "0a1b2c3d"
_FOLDERS = ("infra/a", "infra/b")
_ARN = f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf:{_RUN}"
_TOTALS = {"apply": "Plan: 1 to add, 0 to change, 0 to destroy.", "destroy": "Plan: 0 to add, 0 to change, 1 to destroy."}
_SETTINGS = {"ssm_openci_tf_github_token": "/sample/token"}


class _World:
    """One pull request, and the recorded rows of its runs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, github: FakeGitHub) -> None:
        self.github = github
        self.rows: dict[str, dict[str, Any]] = {}
        self.prompt = 0
        self.request = 0
        self.confirmation = 0
        self.plan_text = ""
        monkeypatch.setattr(render, "list_text_prefix", lambda *_: {"plan-show.out": self.plan_text} if self.plan_text else {})

    def ask(self, action: str = "apply", folders: tuple[str, ...] = _FOLDERS, token: str = _TOKEN) -> int:
        """Post the request and its prompt, as the intent handler does."""
        pins = tuple(
            FolderPlanPin(
                folder=folder, source_run_id="1786000000000.abc12345", plan_sha256="b" * 64,
                plan_artifact_name="plan.tfplan", account_id=_ACCOUNT, tf_runtime="tofu:1.8.8", account_binding={},
            )
            for folder in folders
        )
        record = IntentRecord(
            token=token, trigger_id="trigger", pr_number=PR_NUMBER, action=action, source_run_id="1786000000000.abc12345",
            folders=folders, commit_hash=HEAD_SHA, folder_pins=pins, expires_at=4_000_000_000,
            intent_id="intent-0011223344556677", requested_by="alice",
        )
        self.request = self.github.add_comment("alice", f"tf {action} {','.join(folders)}")
        reviews = [folder_review(pin, f"s3://sample/{pin.folder}", _TOTALS[action]) for pin in pins]
        self.prompt = self.github.add_comment(_BOT, intent_success_comment(record, reviews=reviews))
        return self.prompt

    def confirm(self, action: str = "apply", token: str = _TOKEN) -> None:
        self.confirmation = self.github.add_comment("bob", f"tf {action} confirm {token}")

    def event(self, action: str = "apply", run_id: str = _RUN, folders: tuple[str, ...] = _FOLDERS, **fields: Any) -> dict[str, Any]:
        return {
            "action": action, "run_id": run_id, "folders": list(folders), "settings": _SETTINGS, "execution_arn": _ARN,
            "webhook_info": {
                "repo_name": REPO, "pr_number": PR_NUMBER, "commit_hash": HEAD_SHA, "comment_id": self.confirmation or None,
                "comment_body": f"tf {action} confirm {_TOKEN}", "requested_by": "alice", "confirmed_by": "bob",
            },
            "requested_comment_id": self.request or None, "requested_comment_body": f"tf {action} {','.join(folders)}",
            "intent_comment_id": self.prompt or None, "consumed_confirm_token": _TOKEN, **fields,
        }

    def start(self, **fields: Any) -> None:
        event = self.event(**fields)
        items = [{"folder": folder, "account_id": _ACCOUNT, "grace_seconds": 15} for folder in event["folders"]]
        assert render.handler({**event, "placeholder": True, "map_items": items, "skipped": []}, None) == {
            "placeholder_rendered": True
        }

    def build(
        self, folder: str, action: str = "apply", run_id: str = _RUN, folders: tuple[str, ...] = _FOLDERS, wait: int = 15
    ) -> None:
        number = folders.index(folder) + 1
        following = {"next_grace_seconds": wait} if number < len(folders) else {}
        result = publish_mutation_progress.publish_codebuild_link(
            run_id=run_id, repo_name=REPO, folder=folder, action=action, commit_hash=HEAD_SHA, account_id=_ACCOUNT,
            codebuild_project="openci-tf-worker", codebuild_build_id="openci-tf-worker:11111111-2222-3333-4444-555555555555",
            ssm_github_token_path="/sample/token",
            command_context={
                "comment_id": self.confirmation, "comment_body": f"tf {action} confirm <redacted>",
                "requested_comment_id": self.request, "requested_comment_body": f"tf {action} {','.join(folders)}",
                "intent_comment_id": self.prompt or None,
                "folder_number": number, "folder_count": len(folders), **following,
            },
            run_folders=list(folders),
        )
        assert result["updated"] is True

    def record(self, folder: str, status: str = "succeeded") -> dict[str, Any]:
        row = {
            "folder": folder, "account_id": _ACCOUNT, "execution_id": f"{_RUN}.{folder}", "attempt": 0, "status": status,
            "succeeded": status == "succeeded",
        }
        self.rows[folder] = row
        return row

    def finish(self, **fields: Any) -> None:
        event = self.event(**fields)
        outcomes = [self.rows[folder] for folder in event["folders"]]
        assert render.handler({**event, "outcomes": outcomes, "skipped": []}, None)["rendered"] is True

    def stop(self, failed_step: str = "RunFoldersSequential", **fields: Any) -> None:
        render.handler({**self.event(**fields), "pipeline_failure": {"failed_step": failed_step}}, None)

    def only(self) -> tuple[int, str]:
        [found] = [item for item in self.github.comments.values() if item["user"]["login"] == _BOT]
        return found["id"], found["body"]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    for name in ("LOCKS_TABLE_NAME", "TMP_BUCKET_NAME", "RUN_REGISTRY_TABLE_NAME"):
        monkeypatch.setenv(name, name.lower())
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    world = _World(monkeypatch, FakeGitHub(monkeypatch, pat=_PAT))
    monkeypatch.setattr(render, "get_github_token", lambda _path: _PAT)
    monkeypatch.setattr(publish_mutation_progress, "get_github_token", lambda _path: _PAT)
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: _PAT)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render, "_update_run_registry", lambda *_, **__: None)
    monkeypatch.setattr(render, "get_intent_record", lambda _token: None)
    rows = world.rows
    monkeypatch.setattr(run_registry, "list_folder_records", lambda _run: list(rows.values()))
    monkeypatch.setattr(publish_mutation_progress, "get_folder_record", lambda _run, folder: rows.get(folder))
    monkeypatch.setattr(run_registry, "get_folder_record", lambda _run, folder: rows.get(folder))
    monkeypatch.setattr(run_registry, "get_folder_submission", lambda *_: None)
    monkeypatch.setattr(run_registry, "get_run", lambda _run: {})
    monkeypatch.setattr(publish_mutation_progress, "get_run", lambda _run: {
        "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER}, "sfn_execution_arn": _ARN,
    })
    return world


@pytest.mark.parametrize("repeats", [1, 2], ids=["once", "replayed"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_the_prompt_becomes_the_progress_and_then_the_result(world: _World, action: str, repeats: int) -> None:
    """A replayed state writes the same comment again and never a second one."""
    prompt = world.ask(action)
    world.confirm(action)
    shown = []

    def step(call: Any, **fields: Any) -> None:
        for _ in range(repeats):
            call(action=action, **fields)
            number, body = world.only()
            assert number == prompt
        shown.append(body)

    step(world.start)
    step(world.build, folder="infra/a")
    world.record("infra/a")
    step(world.build, folder="infra/b")
    world.record("infra/b")
    step(world.finish)

    title = action.title()
    confirmed, first, second, result = shown
    assert confirmed.startswith(f"## ⏳ {title} confirmed: 2 folders\n")
    assert "- ⏳ `infra/a`: starts after a wait of 15 seconds" in confirmed
    assert "Confirmed by bob" in confirmed
    running = {"apply": "Applying", "destroy": "Destroying"}[action]
    assert first.startswith(f"## ⏳ {title} in progress: 1 of 2 folders sent to CodeBuild\n")
    assert second.startswith(f"## ⏳ {running} `infra/b` (folder 2 of 2)\n") and "- ✅ `infra/a`: " in second
    assert result.startswith(f"## {title} of 2 folders: 2 succeeded\n") and "⏳" not in result
    for body in shown:
        # The used token is gone at once, and no machine text is visible.
        assert _TOKEN not in body and find_confirm_intent_marker(body) is None
        visible = re.sub(r"<!--.*?-->", "", body)
        assert not any(text in visible for text in ("openci-tf:mutation-run", "openci-tf:intent", ":::", "comment_object_id"))
        assert find_mutation_run_marker(body) is not None
    # The two commands go only when the result is there.
    assert world.request not in world.github.comments and world.confirmation not in world.github.comments


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("wait", [15, 1, 0])
def test_the_wait_of_a_later_folder_does_not_call_the_folder_before_it_running(
    world: _World, action: str, wait: int
) -> None:
    """Nothing edits the comment in that wait, so what it says must still hold after the folder ended."""
    folders = ("infra/a", "infra/b", "infra/c")
    world.ask(action, folders)
    world.confirm(action)
    world.start(action=action, folders=folders)
    for number, folder in enumerate(folders[:2], start=1):
        world.build(folder, action, folders=folders, wait=wait)
        world.record(folder)

        _, body = world.only()
        visible = body.partition("<details>")[0]
        name = {"apply": "Apply", "destroy": "Destroy"}[action]
        assert visible.startswith(f"## ⏳ {name} in progress: {number} of 3 folders sent to CodeBuild\n")
        assert "no result yet" not in visible and "Applying" not in visible and "Destroying" not in visible
        assert f"`{folder}` in account `{_ACCOUNT}`: sent to CodeBuild. Its result appears here when" in visible
        after = {15: "15 seconds after", 1: "1 second after", 0: "directly after"}[wait]
        assert f"- ⏳ `{folders[number]}`: starts {after} `{folder}` succeeds" in visible
        assert ("- 1 folder to start after that" in visible) is (number == 1)
        # Only a wait gives the time to stop the run.
        assert ("during the wait of that folder" in visible) is (wait > 0)
        assert f"executions/details/{_ARN}" in body and "CodeBuild job" in body
        confirmed = [line for line in visible.splitlines() if line.startswith("- ✅")]
        assert [line.split("`")[1] for line in confirmed] == list(folders[: number - 1])

    world.build("infra/c", action, folders=folders)
    _, last = world.only()
    running = {"apply": "Applying", "destroy": "Destroying"}[action]
    assert last.startswith(f"## ⏳ {running} `infra/c` (folder 3 of 3)\n")
    assert "`infra/c` in account" in last and "sent to CodeBuild, no result yet" in last
    assert last.count("- ✅ ") == 2 and "To stop the run" not in last


def test_late_progress_never_replaces_the_result(world: _World) -> None:
    world.ask()
    world.start()
    for folder in _FOLDERS:
        world.record(folder)
    world.finish()
    result = world.only()

    world.build("infra/b")
    world.start()

    assert world.only() == result


def _older_prompt(action: str) -> str:
    """The prompt as releases before the plan review wrote it. Its JSON block is the contract for automation."""
    return (
        f"## tf {action} intent created\n\nPinned commit `{HEAD_SHA}`\n\nRequested by alice.\n\n"
        f"- `infra/a`: pinned\n- `infra/b`: pinned\n\nTo proceed within 10 min: `tf {action} confirm {_TOKEN}`\n\n"
        f'```json\n{{"intent_id": "intent-0011223344556677", "confirm_token": "{_TOKEN}", "expires_at": 4000000000, '
        '"pipeline": null, "step": null}\n```\n'
    )


@pytest.mark.parametrize("stored", [True, False], ids=["stored-id", "no-stored-id"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_prompt_from_an_older_release_still_becomes_the_run(world: _World, action: str, stored: bool) -> None:
    """The controller was upgraded while the prompt was open."""
    world.ask(action)
    prompt = world.prompt
    world.github.comments[prompt]["body"] = _older_prompt(action)
    if not stored:
        world.prompt = 0
    world.confirm(action)
    world.start(action=action)
    for folder in _FOLDERS:
        world.build(folder, action)
        world.record(folder)
    world.finish(action=action)

    [result] = [body for body in world.github.bodies(_BOT) if find_mutation_run_marker(body)]
    assert result.startswith(f"## {action.title()} of 2 folders: 2 succeeded\n")
    assert find_mutation_run_marker(result) == {"run_id": _RUN, "state": "result"}
    assert _TOKEN not in result and "```json" not in result
    # Without the stored id the run writes its own comment and leaves no second one behind.
    assert world.only()[1] == result and (world.only()[0] == prompt) is stored


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_refusal_replaces_a_prompt_from_an_older_release(
    world: _World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    prompt = world.ask(action)
    world.github.comments[prompt]["body"] = _older_prompt(action)
    record = IntentRecord(
        token=_TOKEN, trigger_id="trigger", pr_number=PR_NUMBER, action=action, source_run_id=_RUN, folders=_FOLDERS,
        commit_hash=HEAD_SHA, folder_pins=(), expires_at=4_000_000_000,
        intent_comment_id=prompt, requested_comment_id=world.request,
    )
    monkeypatch.setattr(intent_handler, "get_intent", lambda _token: record)
    monkeypatch.setattr(intent_handler, "confirm_intent", lambda **_: ([IntentGateFailure("sample refusal")], None))
    world.confirm(action)
    event = world.event(action)
    event["webhook_info"]["trigger_id"] = "trigger"
    assert intent_handler.confirm_handler({**event, "confirm_token": _TOKEN}, None)["intent_failed"] is True

    number, body = world.only()
    assert number == prompt and body.startswith(f"## tf {action} refused\n") and "sample refusal" in body
    assert _TOKEN not in body and "```json" not in body


@pytest.mark.parametrize("gone", ["deleted", "other-login"])
def test_a_lost_prompt_gets_one_replacement_for_the_rest_of_the_run(world: _World, gone: str) -> None:
    prompt = world.ask()
    if gone == "deleted":
        del world.github.comments[prompt]
    else:
        world.github.comments[prompt]["user"]["login"] = "old-bot"
    world.start()
    replacement, _ = world.only()
    assert replacement != prompt
    world.build("infra/a")
    for folder in _FOLDERS:
        world.record(folder)
    world.build("infra/b")
    world.finish()

    number, body = world.only()
    assert number == replacement and "2 succeeded" in body


def test_a_comment_deleted_in_the_middle_of_a_run_comes_back_once(world: _World) -> None:
    world.ask()
    world.start()
    del world.github.comments[world.prompt]
    world.build("infra/a")
    replacement, _ = world.only()
    for folder in _FOLDERS:
        world.record(folder)
    world.finish()
    assert world.only()[0] == replacement


@pytest.mark.parametrize(("status", "recovers"), [(403, True), (404, True), (410, True), (422, False), (500, False)])
def test_only_a_comment_that_cannot_be_edited_is_replaced(
    world: _World, monkeypatch: pytest.MonkeyPatch, status: int, recovers: bool
) -> None:
    prompt = world.ask()

    def refuse(_client: GitHubClient, *_: Any) -> None:
        raise requests.HTTPError(response=http_response(status, {}))

    monkeypatch.setattr(GitHubClient, "update_comment", refuse)
    comment = MutationComment(GitHubClient(_PAT), REPO, PR_NUMBER, _RUN, prompt)
    if recovers:
        assert comment.show_progress("applying") != prompt
    else:
        with pytest.raises(requests.HTTPError):
            comment.show_progress("applying")
        assert world.only()[0] == prompt


def _refuse_edits(monkeypatch: pytest.MonkeyPatch, refused: set[int], status: int = 403) -> None:
    """GitHub shows these comments and refuses every edit of them."""
    edit = GitHubClient.update_comment

    def update(client: GitHubClient, repo: str, comment_id: int, body: str) -> None:
        if comment_id in refused:
            raise requests.HTTPError(response=http_response(status, {}))
        edit(client, repo, comment_id, body)

    monkeypatch.setattr(GitHubClient, "update_comment", update)


@pytest.mark.parametrize("end", ["result", "stop"])
@pytest.mark.parametrize("refused_from", ["confirmed", "first-folder"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_prompt_that_cannot_be_edited_gets_one_replacement(
    world: _World, monkeypatch: pytest.MonkeyPatch, action: str, refused_from: str, end: str
) -> None:
    prompt = world.ask(action)
    world.confirm(action)
    if refused_from == "first-folder":
        world.start(action=action)
    frozen = world.github.comments[prompt]["body"]
    _refuse_edits(monkeypatch, {prompt})
    shown = []

    def step(call: Any, **fields: Any) -> None:
        for _ in range(2):
            call(action=action, **fields)
        others = {number: body for number, body in
                  ((item["id"], item["body"]) for item in world.github.comments.values() if item["user"]["login"] == _BOT)
                  if number != prompt}
        assert len(others) == 1
        shown.append(next(iter(others.items())))

    if refused_from == "confirmed":
        step(world.start)
    for folder in _FOLDERS:
        step(world.build, folder=folder)
        world.record(folder, "failed" if end == "stop" and folder == "infra/b" else "succeeded")
    step(world.finish if end == "result" else world.stop)

    assert len({number for number, _ in shown}) == 1
    final = shown[-1][1]
    assert find_mutation_run_marker(final) == {"run_id": _RUN, "state": "result"} and "⏳" not in final
    # An open prompt goes with its used token. One that already shows the run keeps its old text.
    left = world.github.comments.get(prompt)
    assert left is None if refused_from == "confirmed" else left is not None and left["body"] == frozen

    world.build("infra/b", action)
    world.start(action=action)
    assert world.github.comments[shown[-1][0]]["body"] == final
    assert len(world.github.bodies(_BOT)) == (1 if refused_from == "confirmed" else 2)


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_stop_after_a_result_that_cannot_be_edited_warns_in_one_comment(
    world: _World, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    prompt = world.ask()
    world.start()
    for folder in _FOLDERS:
        world.record(folder)
    world.finish()
    _refuse_edits(monkeypatch, {prompt}, status)
    for _ in range(3):
        world.stop("FinalizeRun")
    world.build("infra/b")

    first, second = world.github.bodies(_BOT)
    assert "stopped after it posted this result" not in first
    assert second.count("stopped after it posted this result") == 1 and "2 succeeded" in second


@pytest.mark.parametrize("end", ["result", "stop"])
def test_the_end_of_a_run_shows_also_when_github_does_not_list_the_comments(
    world: _World, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    prompt = world.ask()
    world.confirm()
    world.start()
    started = world.only()
    for folder in _FOLDERS:
        world.record(folder)

    def unlisted(*_: Any) -> None:
        raise requests.HTTPError(response=http_response(500, {}))

    monkeypatch.setattr(GitHubClient, "_issue_comments", unlisted)
    # A newer comment may show more than the prompt, so a step of the run changes and posts nothing.
    with pytest.raises(requests.HTTPError):
        world.build("infra/a")
    assert world.only() == started
    # The cleanup of older comments needs the list too. It comes after the result.
    with pytest.raises(requests.HTTPError):
        world.finish() if end == "result" else world.stop()
    number, body = world.only()
    assert number == prompt and find_mutation_run_marker(body) == {"run_id": _RUN, "state": "result"}


def test_a_replacement_is_never_the_comment_of_another_run_or_person(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = world.ask()
    world.start()
    _refuse_edits(monkeypatch, {prompt})
    marker = f"<!-- openci-tf:mutation-run run:{_RUN} state:result -->"
    others = [
        world.github.add_comment("mallory", f"done\n\n{marker}"),
        world.github.add_comment(_BOT, f"other\n\n{marker.replace(_RUN, _OTHER_RUN)}"),
        world.github.add_comment(_BOT, f"quoted {marker}\n\nlast line"),
    ]
    before = [world.github.comments[number]["body"] for number in others]
    world.build("infra/a")
    for folder in _FOLDERS:
        world.record(folder)
    world.finish()

    assert [world.github.comments[number]["body"] for number in others] == before
    results = [body for body in world.github.bodies(_BOT) if "2 succeeded" in body]
    assert len(results) == 1 and len(world.github.bodies(_BOT)) == 4


def test_a_run_that_stops_shows_it_in_the_same_comment(world: _World) -> None:
    prompt = world.ask()
    world.start()
    world.record("infra/a")
    world.record("infra/b", "failed")
    for _ in range(2):
        world.stop()

    number, body = world.only()
    assert number == prompt
    assert body.startswith("## Apply failed ❌: 2 folders\n")
    assert "| `infra/a` |" in body and "| `infra/b` |" in body
    assert "<summary>❌" in body


def test_a_stop_after_the_result_keeps_the_result_and_warns_once(world: _World) -> None:
    world.ask()
    world.record("infra/a")
    world.record("infra/b", "failed")
    world.finish()
    _, result = world.only()
    for _ in range(2):
        world.stop("FinalizeRun")

    _, body = world.only()
    assert body.startswith(result.rsplit("\n", 1)[0].rstrip())
    assert body.count("openci-tf stopped after it posted this result.") == 1
    assert find_mutation_run_marker(body) == {"run_id": _RUN, "state": "result"}


def test_a_partly_failed_run_shows_every_folder(world: _World) -> None:
    folders = ("infra/a", "infra/b", "infra/c")
    world.ask(folders=folders)
    world.record("infra/a")
    world.record("infra/b", "failed")
    world.record("infra/c", "skipped")
    world.finish(folders=folders)

    _, body = world.only()
    assert body.startswith("## Apply of 3 folders: 1 failed, 1 not run, 1 succeeded\n")
    for folder, marker in (("infra/b", "❌"), ("infra/c", "⏭️"), ("infra/a", "✅")):
        assert f"| `{folder}` |" in body and marker in body.split(f"| `{folder}` |", 1)[1]
    order = [body.index(f"| `{folder}` |") for folder in ("infra/b", "infra/c", "infra/a")]
    assert order == sorted(order)
    # The failed folder is open. The finished one is folded.
    assert "<summary>✅ <code>infra/a</code></summary>" in body and "<code>infra/b</code></summary>" not in body


def test_each_run_keeps_its_own_comment(world: _World) -> None:
    for run_id in (_RUN, _OTHER_RUN):
        prompt = world.ask()
        world.start(run_id=run_id)
        for folder in _FOLDERS:
            world.record(folder)
        world.finish(run_id=run_id)
        assert find_mutation_run_marker(world.github.comments[prompt]["body"]) == {"run_id": run_id, "state": "result"}
    assert len(world.github.bodies(_BOT)) == 2


@pytest.mark.parametrize("finished", [False, True])
def test_a_second_confirmation_leaves_the_run_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch, finished: bool
) -> None:
    prompt = world.ask()
    world.start()
    if finished:
        for folder in _FOLDERS:
            world.record(folder)
        world.finish()
    before = world.github.comments[prompt]["body"]
    used = IntentRecord(
        token=_TOKEN, trigger_id="trigger", pr_number=PR_NUMBER, action="apply", source_run_id=_RUN, folders=_FOLDERS,
        commit_hash=HEAD_SHA, folder_pins=(), expires_at=4_000_000_000, used=True,
        intent_comment_id=prompt, requested_comment_id=world.request,
    )
    monkeypatch.setattr(intent_handler, "get_intent", lambda _token: used)
    monkeypatch.setattr(intent_handler, "confirm_intent", lambda **_: ([IntentGateFailure("token already used")], None))
    world.confirm()
    event = world.event()
    event["webhook_info"]["trigger_id"] = "trigger"
    result = intent_handler.confirm_handler({**event, "confirm_token": _TOKEN}, None)

    assert result["intent_failed"] is True
    assert world.github.comments[prompt]["body"] == before
    refusal = world.github.bodies(_BOT)[-1]
    assert refusal.startswith("## tf apply refused\n") and "token already used" in refusal and _TOKEN not in refusal
    assert len(world.github.bodies(_BOT)) == 2


def test_a_comment_of_a_person_or_a_plan_text_cannot_take_over_the_run(world: _World) -> None:
    forged = f"<!-- openci-tf:mutation-run run:{_RUN} state:result -->"
    person = world.github.add_comment("mallory", f"done\n\n{forged}")
    world.plan_text = f"{_TOTALS['apply']}\n{forged}\n"
    prompt = world.ask(folders=("infra/a",))
    world.start(folders=("infra/a",))
    world.record("infra/a")
    world.finish(folders=("infra/a",))

    assert world.only()[0] == prompt
    assert world.github.comments[person]["body"].startswith("done")
    assert world.only()[1].count(forged) == 1


def test_the_largest_result_keeps_every_folder_and_its_marker(world: _World) -> None:
    folders = tuple(f"infra/{index:02d}-".ljust(120, "x") for index in range(50))
    world.plan_text = (
        "Terraform will perform the following actions:\n\n" + "".join(
            f'  # test_thing.n[{index}] will be created\n  + resource "test_thing" "n" {{\n      + note = "{"v" * 80}"\n    }}\n\n'
            for index in range(200)
        ) + "Plan: 200 to add, 0 to change, 0 to destroy.\n"
    )
    for index, folder in enumerate(folders):
        world.record(folder, "failed" if index == 40 else "succeeded")
    world.finish(folders=folders)

    _, body = world.only()
    assert len(body) <= _MAX_COMMENT_CHARS and "Comment truncated" not in body
    assert body.startswith("## Apply of 50 folders: 1 failed, 49 succeeded\n")
    assert all(f"| `{folder}` |" in body for folder in folders)
    assert "left out to fit this comment" in body
    assert body.count("<details>") == body.count("</details>") and body.count("```") % 2 == 0
    assert find_mutation_run_marker(body) == {"run_id": _RUN, "state": "result"}
    found = classify_comment_body(body)
    assert found is not None and found.kind == "terminal"


def test_an_upgrade_in_the_middle_of_a_run_leaves_no_old_progress(world: _World) -> None:
    """The release before this one posted several progress comments with visible last lines."""
    object_id = f"comment_object_id: {REPO}:::pr-{PR_NUMBER}::apply"
    for body in (
        f"## ⏳ Apply in progress — `infra/a`\n\n- Run ID: `{_RUN}`\n\n{object_id}:infra/a",
        f"⏳ Apply running: 1 folder\n\n- Run ID: `{_RUN}`\n\n{object_id}:all",
        f"## ⏳ Apply in progress — `infra/a`\n\n#openci-tf:::status_comment\t{_RUN}\t1700003600",
    ):
        world.github.add_comment(_BOT, body)
    other = world.github.add_comment(_BOT, f"⏳ Apply running: 1 folder\n\n- Run ID: `{_OTHER_RUN}`\n\n{object_id}:infra/z")
    for folder in _FOLDERS:
        world.record(folder)
    world.finish()

    assert other in world.github.comments
    assert sum("2 succeeded" in body for body in world.github.bodies(_BOT)) == 1
    assert len(world.github.bodies(_BOT)) == 2


def test_pipeline_apply_terminal_aggregate_omits_confirmation_note() -> None:
    body = pipeline_mutation_aggregate_comment(
        action="apply",
        pipeline="core",
        checkpoint_count=2,
        checkpoint_rows=[
            {
                "checkpoint_index": 1,
                "folder": "infra/a",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 1 to add",
                "pinned_plan_artifact": "plan.tfplan",
                "confirmation_status": "Confirmed ✅",
                "result_label": "Apply succeeded ✅",
                "succeeded": True,
            },
            {
                "checkpoint_index": 2,
                "folder": "infra/b",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 3 to add",
                "pinned_plan_artifact": "plan.tfplan",
                "confirmation_status": "Confirmed ✅",
                "result_label": "Apply succeeded ✅",
                "succeeded": True,
            },
        ],
        footer="> [!NOTE]\n> Every step of pipeline `core` has a confirmed success (2 folders applied).",
        metadata_lines=[f"- Run ID: `{_RUN}`"],
    )

    assert "> [!IMPORTANT]" not in body
    assert "> [!CAUTION]" not in body
    assert "**2 checkpoints** · **2 confirmed succeeded**\n" in body
    assert body.count("<details>") == body.count("</details>")
    assert len(body.encode("utf-8")) <= 65_536


def test_pipeline_destroy_terminal_aggregate_omits_confirmation_note() -> None:
    body = pipeline_mutation_aggregate_comment(
        action="destroy",
        pipeline="core",
        checkpoint_count=2,
        checkpoint_rows=[
            {
                "checkpoint_index": 1,
                "folder": "infra/b",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 0 to add, 0 to change, 3 to destroy",
                "pinned_plan_artifact": "destroy.plan.tfplan",
                "confirmation_status": "Confirmed ✅",
                "result_label": "Destroy succeeded ✅",
                "succeeded": True,
            },
            {
                "checkpoint_index": 2,
                "folder": "infra/a",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 0 to add, 0 to change, 1 to destroy",
                "pinned_plan_artifact": "destroy.plan.tfplan",
                "confirmation_status": "Confirmed ✅",
                "result_label": "Destroy succeeded ✅",
                "succeeded": True,
            },
        ],
        footer="> [!NOTE]\n> Every step of pipeline `core` has a confirmed success (2 folders destroyed).",
    )

    assert "> [!CAUTION]" not in body
    assert "fresh destroy plan" not in body.split("**2 checkpoints**", 1)[0]


def test_plan_pending_aggregate_shows_fresh_plan_safety_note() -> None:
    body = pipeline_mutation_aggregate_comment(
        action="apply",
        pipeline="core",
        checkpoint_count=2,
        checkpoint_rows=[
            {
                "checkpoint_index": 1,
                "folder": "infra/a",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 1 to add",
                "pinned_plan_artifact": "plan.tfplan",
                "confirmation_status": "Confirmed ✅",
                "result_label": "Apply succeeded ✅",
                "succeeded": True,
            },
            {
                "checkpoint_index": 2,
                "folder": "infra/b",
                "account_id": "123456789012",
                "plan_show_text": "Plan: 3 to add",
                "pinned_plan_artifact": "plan.tfplan",
                "confirmation_status": "Confirmation required",
                "result_label": "Plan ready ⏳",
            },
        ],
    )

    assert "> [!IMPORTANT]" in body
    assert "fresh plan" in body
