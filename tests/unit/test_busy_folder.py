# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A confirmed change that meets a busy folder, from the lock row to the pull request comment."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.core.errors import ConfigResolutionError, LockHeldError
from src.domain.locks import run_lock
from src.platform.aws import run_registry
from src.services.api import handler as api
from src.services.render import handler as render
from src.services.resolve import validate_and_resolve as resolve
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO
from tests.unit.test_mutation_comment_lifecycle import _ACCOUNT, _OTHER_RUN, _RUN, _World, world  # noqa: F401
from tests.unit.test_plan_summary import registry  # noqa: F401

_BINDING = {
    "account_id": _ACCOUNT, "readonly_role_name": "openci-tf-executor-readonly",
    "poweruser_role_name": "openci-tf-executor-poweruser", "external_id": "openci-tf-0123456789abcdef", "max_ttl": 3600,
}
_HOLDER = {"action": "destroy", "notification_target": {"type": "github_pr", "pr_number": 12}}


def _refused(operation: str, code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, operation)


class _Locks:
    """The locks table with one folder that is already taken."""

    name = "locks"

    def __init__(self, folder: str, holder_run_id: str | None) -> None:
        self.key = {"pk": "lock", "sk": f"{REPO}/{folder}"}
        self.row = {"holder_execution_id": f"{holder_run_id}.x", "holder_run_id": holder_run_id} if holder_run_id else {}
        self.taken: list[str] = []
        self.released: list[str] = []

    def get_item(self, *, Key: dict[str, str], **_: Any) -> dict[str, Any]:
        return {"Item": self.row} if Key == self.key and self.row else {}

    def write(self, *, transact_items: list[dict[str, Any]]) -> None:
        item = transact_items[0]["Put"]["Item"]
        if item["sk"] == self.key["sk"]:
            raise _refused("TransactWriteItems", "TransactionCanceledException")
        self.taken.append(item["sk"])


@pytest.fixture
def stop(world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:  # noqa: F811
    """Confirm a change whose last folder is busy, and render what the state machine passes on."""

    def run(
        action: str = "apply", folders: tuple[str, ...] = ("infra/a",), *, holder: str | None = _OTHER_RUN,
        record: dict[str, Any] | None = _HOLDER, readable: bool = True, pipeline: bool = False,
    ) -> tuple[str, _Locks, dict[str, Any]]:
        for folder in folders:
            config = tmp_path / folder / ".openci_tf" / "config.yaml"
            config.parent.mkdir(parents=True)
            config.write_text("account_alias: target\n", encoding="utf-8")
        locks, runs, busy = _Locks(folders[-1], holder), {_RUN: {"status": "running"}}, {}

        def get_run(run_id: str) -> dict[str, Any] | None:
            if run_id == _RUN:
                return runs[_RUN]
            if not readable:
                raise _refused("GetItem", "AccessDeniedException")
            return record

        for name, fake in {
            "get_github_token": lambda *_: "token", "validate_clone_source": lambda url, *_: url,
            "shallow_clone": lambda *_, **__: str(tmp_path), "cleanup_clone": lambda *_: None,
            "set_run_deadline": lambda *_: None, "put_folder_gate_observations": lambda **_: None, "get_run": get_run,
            "set_run_pipeline_metadata": lambda *_, **__: None,
            "set_run_failure": lambda run_id, **failure: runs[run_id].update(failure=failure),
            "put_run_busy_folder": lambda _run, fact: busy.update(fact),
        }.items():
            monkeypatch.setattr(resolve, name, fake)
        monkeypatch.setattr(run_registry, "get_run", get_run)
        monkeypatch.setattr(run_registry, "get_run_busy_folder", lambda _run: busy)
        monkeypatch.setattr(resolve.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: locks))
        monkeypatch.setattr(run_lock, "transact_write_items", locks.write)
        monkeypatch.setattr(run_lock, "release_all", lambda _table, run_id: locks.released.append(run_id))

        world.ask(action, folders)
        world.confirm(action)
        event = world.event(action, folders=folders)
        event["settings"] = {
            **event["settings"], "git_url": f"https://github.com/{REPO}.git", "ssm_infracost_api_key": "",
            "upstream_urls": {name: f"https://downloads.example/{name}" for name in ("tofu", "tfsec", "infracost")},
        }
        event["webhook_info"]["trigger_id"] = "trigger"
        if pipeline:
            event["webhook_info"] |= {"pipeline": "data", "pipeline_step_index": 2, "pipeline_step_count": 3}
        event |= {
            "intent_confirmed": True, "source_plan_run_id": "1786000000000.abc12345",
            "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
            "folder_pins": {
                folder: {"source_run_id": "1786000000000.abc12345", "account_id": _ACCOUNT, "account_binding": _BINDING}
                for folder in folders
            },
        }
        with pytest.raises(ConfigResolutionError) as stopped:
            resolve.handler(event, None)
        # The state machine catches the error by this exact name.
        assert type(stopped.value).__name__ == "ConfigResolutionError"
        state = render.handler({"normalize_config_error": True, "state": event}, None)
        render.handler({**state, "execution_arn": event["execution_arn"]}, None)
        body = world.only()[1]
        # A repeated state changes nothing.
        render.handler({**state, "execution_arn": event["execution_arn"]}, None)
        assert world.only()[1] == body
        return body, locks, {**runs[_RUN]["failure"], "busy": busy}

    return run


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_busy_folder_is_named_with_its_holder_and_the_way_back(stop: Any, action: str) -> None:
    body, _, failure = stop(action)
    plan = "tf plan infra/a" if action == "apply" else "tf plan --destroy infra/a"
    assert body.startswith(f"## {action.capitalize()} not started ⏭️: `infra/a`\n")
    assert "`infra/a` is in use by another run (destroy) from PR #12." in body
    assert "did not start any folder, so this run changed nothing" in body
    assert "wait until that run ends" in body and f"comment `{plan}`" in body
    assert f"comment `tf {action} infra/a` and confirm again" in body and "used up" in body
    assert "could not be resolved" not in body and "fix" not in body.lower() and "ordered mutation" not in body
    assert failure == {
        "stage": "resolve", "summary": "another run holds folder 'infra/a', so nothing was started",
        "busy": {"folder": "infra/a", "run_id": _OTHER_RUN, "action": "destroy", "pr_number": 12},
    }


def test_the_folders_that_were_free_are_given_back(stop: Any) -> None:
    body, locks, _ = stop("apply", ("infra/a", "infra/b"))
    assert locks.taken == [f"{REPO}/infra/a"] and locks.released == [_RUN]
    assert "`infra/a`, `infra/b`" in body.splitlines()[0]
    assert "`infra/b` is in use by" in body and "`infra/a` is in use by" not in body


def test_a_busy_pipeline_step_names_its_own_commands(stop: Any) -> None:
    body, _, _ = stop("apply", pipeline=True)
    assert body.startswith("## Apply not started ⏭️: pipeline `data` step 2\n")
    assert "`infra/a` is in use by another run (destroy) from PR #12." in body
    assert "`tf plan pipeline data`" in body and "`tf apply pipeline data step 2`" in body


@pytest.mark.parametrize(
    "holder",
    [
        {"holder": None}, {"record": None}, {"readable": False},
        {"record": {"notification_target": {"type": "none"}}},
    ],
    ids=["lock_just_freed", "run_expired", "run_not_readable", "api_run"],
)
def test_an_unknown_holder_is_not_guessed(stop: Any, holder: dict[str, Any]) -> None:
    body, _, _ = stop(**holder)
    assert "`infra/a` is in use by another run. openci-tf did not start" in body
    assert "PR #" not in body


def test_a_repeated_attempt_does_not_blame_its_own_lock_on_another_run(stop: Any) -> None:
    body, _, failure = stop(holder=_RUN)
    assert "another run" not in body and failure["busy"] == {}


def test_the_api_does_not_name_the_run_that_holds_the_folder(
    monkeypatch: pytest.MonkeyPatch, registry: Any,  # noqa: F811
) -> None:
    """A caller who may read this plan may not be allowed to know of the destroy that stopped it."""
    registry.items["run#1.a", "meta"] = {"pk": "run#1.a", "sk": "meta", "action": "plan", "expire_ttl": 4_000_000_000}
    registry.items["run#1.b", "meta"] = {"pk": "run#1.b", "sk": "meta", "expire_ttl": 4_000_000_000, **_HOLDER}
    monkeypatch.setattr(registry, "update_item", lambda **call: registry.items["run#1.a", "meta"].update(
        failure=call["ExpressionAttributeValues"][":failure"]
    ), raising=False)
    error = ConfigResolutionError("folder 'infra/a' is locked during pipeline resolution")
    error.__cause__ = LockHeldError("held", folder="infra/a", holder_run_id="1.b")
    resolve._record_failure("1.a", error)
    assert run_registry.get_run_busy_folder("1.a") == {
        "folder": "infra/a", "run_id": "1.b", "action": "destroy", "pr_number": 12
    }
    shown = json.dumps(api._run_response_record(run_registry.get_run("1.a")))
    assert "another run holds folder 'infra/a'" in shown
    assert "1.b" not in shown and "destroy" not in shown and "12" not in shown


def test_the_record_of_a_skipped_folder_does_not_keep_its_holder(
    monkeypatch: pytest.MonkeyPatch, registry: Any,  # noqa: F811
) -> None:
    """Resolution passes the holder on to the comment alone. Every reader of the run gets the folder record."""
    monkeypatch.setattr(run_registry, "update_run_status", lambda *_, **__: None)
    skipped = {"folder": "infra/a", "account_id": _ACCOUNT, "status": "in_progress", "reply": "busy", "holder_run_id": "1.b"}
    render._update_run_registry({"run_id": "1.a"}, [], "plan", skipped=[skipped])
    assert registry.items and "1.b" not in json.dumps([dict(item) for item in registry.items.values()], default=str)
    assert [item["outcome"] for item in registry.items.values() if "outcome" in item] == [{"reply": "busy"}]


def test_a_busy_pipeline_plan_is_not_a_configuration_error() -> None:
    outcome = {"folder": "config", "status": "infrastructure_error", "error": "x", "busy": {"folder": "infra/a"}}
    body = render.folder_comment("config", outcome, {}, action="plan", commit_hash=HEAD_SHA, pipeline="data")
    assert body.startswith("## Plan not started ⏭️: pipeline `data`\n")
    assert "openci-tf configuration error" not in body and "`tf plan pipeline data`" in body and "confirm" not in body
