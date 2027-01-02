# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Follow the rendered read state machine with the real resolve, render and finalize handlers.

Only the clone, GitHub, S3, the lock table, the registry tables and the child execution are
fakes. The walk proves the graph and the code behind it, not how AWS runs them.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.core.errors import LockHeldError
from src.platform.aws import run_registry, s3 as aws_s3
from src.platform.aws.run_registry.step_index import registry_step_index_from_state
from src.services import unmerged_apply
from src.services.orchestration import finalize_run
from src.services.render import handler as render
from src.services.render import publication as render_publication
from src.services.resolve import validate_and_resolve as resolve
from tests.helpers.asl_reachability import render_github_pr_delivery_definition
from tests.helpers.comment_client import CommentClient

RUN_ID = "1787660208876.7e34ddd6"
ACCOUNT = "123456789012"
_CHILD = "arn:aws:states:::states:startExecution.sync:2"
_START_EXECUTION = "arn:aws:states:::states:startExecution"
_FINALIZE = {"FinalizeRun", "FinalizeAfterRenderFailure"}
_GITHUB_COMMENT_STATES = frozenset({"RenderPR", "DeliverGithubPR", "StartGithubDelivery"})
_PLAN_OUTPUT = {"plan": "tf/plan.out", "plan_destroy": "destroy.plan.out", "drift": "tf/plan.out"}


def _lookup(state: Any, path: str) -> tuple[bool, Any]:
    """Resolve a reference path. The second value has a meaning only when the first is true."""
    value = state
    for name in path.removeprefix("$").replace("[", ".").replace("]", "").split(".")[1:]:
        if isinstance(value, list) and name.isdigit() and int(name) < len(value):
            value = value[int(name)]
        elif isinstance(value, dict) and name in value:
            value = value[name]
        else:
            return False, None
    return True, value


def _matches(rule: dict[str, Any], state: dict[str, Any]) -> bool:
    if "And" in rule:
        return all(_matches(check, state) for check in rule["And"])
    present, value = _lookup(state, rule["Variable"])
    if "IsPresent" in rule:
        return present is rule["IsPresent"]
    assert present, f"{rule['Variable']} is read without a value"
    if "StringEquals" in rule:
        return value == rule["StringEquals"]
    return value is rule["BooleanEquals"]


def _resolve(template: dict[str, Any], state: dict[str, Any], item: Any = None) -> dict[str, Any]:
    """Resolve parameters. A missing path fails, as it ends a real run."""
    resolved = {}
    for name, value in template.items():
        if name.endswith(".$"):
            name = name[:-2]
            if value == "$$.Execution.Id":
                value = f"arn:aws:states:us-east-1:{ACCOUNT}:execution:openci-tf:{RUN_ID}"
            elif isinstance(value, str) and value.startswith("States.Format("):
                formatted = re.fullmatch(r"States\.Format\('([^']*)', (.+)\)", value)
                if not formatted:
                    raise ValueError(f"unsupported States.Format reference {value!r}")
                pattern, path = formatted.group(1), formatted.group(2)
                present, bound = _lookup(state, path)
                assert present, f"{path} has no value"
                value = pattern.format(bound)
            else:
                source = {"$": item} if value.startswith("$$.Map.Item.Value") else None
                path = value.replace("$$.Map.Item.Value", "$.$", 1) if source else value
                present, value = _lookup(source or state, path)
                assert present, f"{path} has no value"
        elif isinstance(value, dict) and any(str(key).endswith(".$") for key in value):
            value = _resolve(value, state, item)
        else:
            value = copy.deepcopy(value)
        resolved[name] = value
    return resolved


class ReadRun:
    """One read run of a small repository, and what it leaves behind."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clone: Path, folders: list[str]) -> None:
        for folder in folders:
            config = clone / folder / ".openci_tf" / "config.yaml"
            config.parent.mkdir(parents=True)
            config.write_text("account_alias: target\n", encoding="utf-8")
        self.clone = clone
        self.failed_plans: set[str] = set()
        self.failed_starts: set[str] = set()
        self.broken_states: set[str] = set()
        self.broken_comments = False
        self.drifted: set[str] = set()
        self.changed_files = [{"filename": f"{folder}/main.tf", "status": "modified"} for folder in folders]
        self.path: list[str] = []
        self.maps: list[list[dict[str, Any]]] = []
        self.locks: dict[str, str] = {}
        self.rows: dict[str, dict[str, Any]] = {}
        self.run: dict[str, Any] = {"status": "running"}
        self.comments: dict[str, str] = {}
        self.review_only: dict[str, list[str]] = {}
        self.busy: dict[str, Any] = {}
        self._bundle_bytes: dict[str, bytes] = {}
        self._publication_pending: dict[str, dict[str, Any]] = {}
        self._github_delivery_graph: dict[str, Any] | None = None
        # An apply or destroy writes its one comment here.
        self.github = CommentClient()
        self._action = ""
        self._wire(monkeypatch)

    def _wire(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("LOCKS_TABLE_NAME", "RUN_REGISTRY_TABLE_NAME", "TMP_BUCKET_NAME"):
            monkeypatch.setenv(name, name.lower())
        tables = SimpleNamespace(Table=lambda _name: object())
        self.alias = SimpleNamespace(
            account_id=ACCOUNT,
            role_name="openci-tf-executor-readonly",
            poweruser_role_name=None,
            external_id="openci-tf-0123456789abcdef",
            max_ttl=3600,
            enable_apply=False,
        )
        fakes: dict[Any, dict[str, Any]] = {
            resolve: {
                "get_github_token": lambda *_: "token",
                "validate_clone_source": lambda url, *_: url,
                "resolve_rules": lambda *_, **__: (None, None),
                "shallow_clone": lambda *_, **__: str(self.clone),
                "cleanup_clone": lambda *_: None,
                "load_account_alias": lambda *_: self.alias,
                "_changed_files_for_pinned_pr": lambda *_: self.changed_files,
                "set_run_deadline": lambda *_: None,
                "set_run_failure": lambda _run, **failure: self.run.update(failure=failure),
                "set_run_pipeline_metadata": lambda *_, **fields: self.run.update(fields),
                "put_folder_gate_observations": lambda **_: None,
                "put_run_busy_folder": lambda _run, busy: self.busy.update(busy),
                "get_run": lambda _run: None,
                "put_run_review_only": lambda _run, folders: self.review_only.update(folders),
                "boto3": SimpleNamespace(resource=lambda *_: tables),
            },
            resolve.run_lock: {
                "acquire": self._acquire,
                "release": self._release,
                "release_all": self._release_all,
            },
            render.run_lock: {
                "acquire": self._acquire,
                "release": self._release,
                "release_all": self._release_all,
            },
            render: {
                "get_github_token": lambda *_: "token",
                "GitHubClient": lambda *_: self.github,
                "_artifact_list_prefix": lambda **scope: scope["folder"],
                "list_text_prefix": self._artifacts,
                "_plan_artifact_metadata": lambda *_, **__: None,
                "_grant_pipeline_checkpoint_registry": lambda *_a, **_k: None,
                "_delete_and_repost": self._comment,
                "_delete_and_repost_unmanaged": lambda _c, _r, _p, body: self._comment(
                    None, None, None, body, "pipeline-failure", ""
                ),
                "_delete_generated_comment": lambda *_, **__: None,
                "_delete_transient_status_comment": lambda *_: [],
                "_cleanup_terminal_mutation_comments": lambda *_: None,
                "delete_acknowledged_command_comment": lambda *_: None,
                "boto3": SimpleNamespace(resource=lambda *_: tables),
            },
            run_registry: {
                "put_folder_record": self._put_row,
                "get_folder_record": lambda _run, folder: self.rows.get(folder),
                "get_run_review_only": lambda _run: self.review_only,
                "get_run_busy_folder": lambda _run: self.busy,
                "list_folder_records": lambda _run: list(self.rows.values()),
                "get_run": lambda _run: self.run,
                "find_latest_successful_pipeline_checkpoint": lambda **_: None,
                "update_run_status": self._end_run,
            },
            aws_s3: {
                "put_text": self._put_bundle_text,
                "get_object_bytes": self._get_bundle_bytes,
            },
            unmerged_apply: {"get_folder_submission": lambda *_: None},
            finalize_run: {
                "dynamo_table": lambda *_: object(),
                "put_folder_record": self._put_row,
                "get_folder_attempt": lambda _run, folder, _attempt: self.rows.get(folder),
                "finalize_run_if_running": self._finalize,
            },
        }
        for target, replacements in fakes.items():
            for name, fake in replacements.items():
                monkeypatch.setattr(target, name, fake)
        monkeypatch.setattr(render_publication, "put_run_publication_pending", self._put_publication_pending)
        monkeypatch.setattr(
            render_publication, "get_run_publication_pending", lambda run_id: self._publication_pending.get(run_id)
        )
        monkeypatch.setattr(render_publication, "mark_run_publication_delivered", self._mark_publication_delivered)
        monkeypatch.setattr(render_publication, "put_text", self._put_bundle_text)
        monkeypatch.setattr(render_publication, "get_object_bytes", self._get_bundle_bytes)

    # Tables

    def _acquire(self, _table: Any, _repo: str, folder: str, execution_id: str, *_: Any) -> None:
        if folder in self.locks:
            # An execution id is the run id, a digest of the folder and the attempt.
            run_id, *rest = self.locks[folder].rsplit(".", 2)
            raise LockHeldError(
                f"run already in progress (exec {self.locks[folder]})", folder=folder, holder_run_id=run_id if rest else ""
            )
        self.locks[folder] = execution_id

    def _release(self, _table: Any, _repo: str, folder: str, execution_id: str) -> None:
        if self.locks.get(folder) == execution_id:
            del self.locks[folder]

    def _release_all(self, _table: Any, run_id: str) -> int:
        owned = [folder for folder, holder in self.locks.items() if holder.startswith(run_id)]
        for folder in owned:
            del self.locks[folder]
        return len(owned)

    def _put_publication_pending(self, run_id: str, **fields: Any) -> None:
        self._publication_pending[run_id] = dict(fields)

    def _mark_publication_delivered(self, run_id: str, *, commit_hash: str) -> bool:
        pending = self._publication_pending.get(run_id)
        if not pending:
            return False
        if str(pending.get("commit_hash") or "").lower() != commit_hash.lower():
            return False
        pending["delivered_at"] = 1
        return True

    def _put_bundle_text(self, *, bucket: str, key: str, body: str | bytes) -> None:
        self._bundle_bytes[f"s3://{bucket}/{key}"] = body if isinstance(body, bytes) else body.encode("utf-8")

    def _get_bundle_bytes(self, bucket: str, key: str, _max_bytes: int) -> bytes | None:
        return self._bundle_bytes.get(f"s3://{bucket}/{key}")

    def _load_github_delivery_graph(self) -> dict[str, Any]:
        if self._github_delivery_graph is None:
            self._github_delivery_graph = render_github_pr_delivery_definition()
        return self._github_delivery_graph

    def _put_row(self, **row: Any) -> None:
        """The first row of an attempt stays. A replay must agree with it, as in the registry."""
        stored = self.rows.setdefault(row["folder"], row)
        for name in ("execution_id", "status", "step_index", "account_id"):
            assert stored[name] == row[name], f"attempt item replay mismatch on {name}"

    def _end_run(self, _run: str, status: str, *, drift_detected: bool | None = None) -> None:
        self.run.update(status=status, drift_detected=drift_detected)

    def _finalize(self, _run: str, status: str) -> None:
        if self.run["status"] == "running":
            self.run["status"] = status

    # GitHub and S3

    def _comment(self, _client: Any, _repo: Any, _pr: Any, body: str, action: str, folder: str, **_: Any) -> int:
        if self.broken_comments and _GITHUB_COMMENT_STATES.intersection(self.path):
            raise RuntimeError("GitHub is down")
        self.comments[folder or action] = body
        return len(self.comments)

    def _artifacts(self, _bucket: str, folder: str, *_: Any) -> dict[str, str]:
        if folder in self.failed_plans:
            return {}
        return {_PLAN_OUTPUT[self._action]: f"# plan of {folder}\nPlan: 1 to add, 0 to change, 0 to destroy."}

    # The state machine

    def _child(self, item: dict[str, Any]) -> dict[str, Any]:
        """The folder's own execution: collect stores the row before it returns."""
        folder = item["folder"]
        if folder in self.failed_starts:
            raise RuntimeError("child execution did not start")
        succeeded = folder not in self.failed_plans
        output: dict[str, Any] = {
            "exec_id": item["execution_id"],
            "succeeded": succeeded,
            "attempt": 0,
            "pointers": {},
        }
        if not succeeded:
            output["error"] = "plan failed"
        if item["action"] == "drift" and succeeded:
            output["drift_detected"] = folder in self.drifted
        self._put_row(
            folder=folder,
            execution_id=item["execution_id"],
            account_id=item["account_id"],
            status="succeeded" if succeeded else "failed",
            step_index=registry_step_index_from_state(item["step_index"]),
        )
        return {"Output": output}

    def _task(self, name: str, step: dict[str, Any], state: dict[str, Any]) -> Any:
        if name in self.broken_states:
            raise RuntimeError(f"{name} is down")
        payload = _resolve(step["Parameters"], state) if "Parameters" in step else copy.deepcopy(state)
        resource = step.get("Resource", "")
        if resource == _CHILD:
            return self._child(payload["Input"])
        if resource == _START_EXECUTION or name == "StartGithubDelivery":
            nested = payload.get("Input")
            delivery_event = _resolve(nested, state) if isinstance(nested, dict) else payload
            # startExecution (not .sync) returns after the child is started. Delivery failures are
            # independent; the outer run still routes through RouteAfterGithubDelivery.
            try:
                self._walk(self._load_github_delivery_graph(), delivery_event, self.path)
            except AssertionError:
                raise
            except Exception:
                pass
            return None
        if name == "ValidateAndResolve":
            return resolve.handler(payload, None)
        return (finalize_run if name in _FINALIZE else render).handler(payload, None)

    def _map(self, step: dict[str, Any], state: dict[str, Any]) -> list[dict[str, Any]]:
        items = [
            _resolve(step["ItemSelector"], state, item)
            for item in _lookup(state, step["ItemsPath"])[1]
        ]
        self.maps.append(items)
        return [self._walk(step["Iterator"], item, []) for item in items]

    def _walk(self, graph: dict[str, Any], state: dict[str, Any], path: list[str]) -> dict[str, Any]:
        name = graph["StartAt"]
        while True:
            path.append(name)
            step = graph["States"][name]
            if step["Type"] == "Fail":
                return state
            if step["Type"] == "Choice":
                name = next(
                    (rule["Next"] for rule in step["Choices"] if _matches(rule, state)), step["Default"]
                )
                continue
            ending = step
            result = step.get("Result", state)
            try:
                if step["Type"] == "Task":
                    result = self._task(name, step, state)
                elif step["Type"] == "Map":
                    result = self._map(step, state)
            except Exception as error:
                ending = next(
                    (
                        catch
                        for catch in step.get("Catch", [])
                        if {type(error).__name__, "States.ALL"} & set(catch["ErrorEquals"])
                    ),
                    None,
                )
                if ending is None or isinstance(error, AssertionError):
                    raise
            target = ending.get("ResultPath", "$")
            if target == "$":
                state = result
            elif target is not None:
                state = {**state, target.removeprefix("$."): result}
            if step.get("End"):
                return state
            name = ending["Next"]

    def start(self, definition: dict[str, Any], *, action: str, **event: Any) -> str:
        """Run to the end and return the name of the last state."""
        self._action = action
        self._walk(
            definition,
            {
                "run_id": RUN_ID,
                "action": action,
                "folders": [],
                "all_flag": False,
                "affected_flag": False,
                "notification_target": {"type": "github_pr", "pr_number": 1},
                "webhook_info": {
                    "repo_name": "org/repo",
                    "commit_hash": "a" * 40,
                    "trigger_id": "trigger",
                    "pr_number": 1,
                },
                "settings": {
                    "git_url": "https://github.com/org/repo.git",
                    "ssm_openci_tf_github_token": "/openci-tf/github/token",
                    "ssm_infracost_api_key": "",
                    "upstream_urls": {
                        name: f"https://downloads.example/{name}" for name in ("tofu", "tfsec", "infracost")
                    },
                },
                **event,
            },
            self.path,
        )
        return self.path[-1]
