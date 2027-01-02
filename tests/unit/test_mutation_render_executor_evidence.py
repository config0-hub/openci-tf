# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render and registry honor the executor recorded at mutation submission."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from src.platform.aws import engine, run_registry
from src.services.render import handler as render
from src.services.run_folder import notify as notify_mod
from tests.helpers.comment_client import CommentClient


_RUN = "1787000000000.abc12345"
_FOLDER = "terraform/eu-west-1/02-ec2"
_ACCOUNT = "123456789012"
_EXEC = "1787000000000.abc12345.terraform.eu-west-1.02-ec2.0"
_BUILD = "engine-project:01234567-89ab-cdef-0123-456789abcdef"
_HUB = "210987654321"


class _Registry:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.submissions: dict[tuple[str, int], dict[str, Any]] = {}
        monkeypatch.setattr(
            run_registry,
            "get_folder_submission",
            lambda _run, folder, attempt: self.submissions.get((folder, attempt)),
        )
        monkeypatch.setattr(
            run_registry,
            "record_folder_submission_notification",
            lambda **kwargs: self._record_notification(**kwargs),
        )

    def _record_notification(self, **kwargs: Any) -> None:
        folder = str(kwargs["folder"])
        attempt = int(kwargs["attempt"])
        key = (folder, attempt)
        row = dict(self.submissions.get(key, {}))
        row.update({k: v for k, v in kwargs.items() if k not in {"notification_status", "notification_error"}})
        status = kwargs["notification_status"]
        row["notification_status"] = status
        if kwargs.get("execution_target") == "lambda":
            row["execution_target"] = "lambda"
        self.submissions[key] = row

    def seed_submission(self, *, execution_target: str) -> None:
        self.submissions[_FOLDER, 0] = {
            "folder": _FOLDER,
            "account_id": _ACCOUNT,
            "execution_id": _EXEC,
            "attempt": 0,
            "execution_target": execution_target,
            "codebuild_build_id": _BUILD if execution_target == "codebuild" else None,
        }


def _stub_render(monkeypatch: pytest.MonkeyPatch) -> CommentClient:
    client = CommentClient()
    monkeypatch.setattr(render, "GitHubClient", lambda _: client)
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setenv("ENGINE_CODEBUILD_PROJECT_NAME", "engine-project")
    monkeypatch.setenv("ENGINE_CODEBUILD_ACCOUNT_ID", _HUB)
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: object()))
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *_args, **_kw: {
            "plan-show.out": "Plan: 0 to add, 0 to change, 1 to destroy",
            "apply.out": "Apply complete! Resources: 1 added.",
        },
    )
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_delete_generated_comment", lambda *_, **__: None)
    monkeypatch.setattr(render, "_delete_transient_status_comment", lambda *_, **__: [])
    monkeypatch.setattr(render, "_delete_pipeline_plan_preview_placeholder", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(render, "_cleanup_terminal_mutation_comments", lambda *_, **__: [])
    return client


def test_lambda_terminal_render_skips_codebuild_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = _Registry(monkeypatch)
    registry.seed_submission(execution_target="lambda")
    lookups: list[str] = []
    monkeypatch.setattr(engine, "resolve_codebuild_build_id", lambda *_a, **_k: lookups.append("called"))
    monkeypatch.setattr(render, "_update_run_registry", lambda *_a, **_k: None)
    client = _stub_render(monkeypatch)
    render.handler(
        {
            "action": "apply",
            "run_id": _RUN,
            "webhook_info": {
                "repo_name": "org/repo",
                "pr_number": 22,
                "commit_hash": "a" * 40,
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
            "outcomes": [
                {
                    "folder": _FOLDER,
                    "account_id": _ACCOUNT,
                    "execution_id": _EXEC,
                    "attempt": 0,
                    "succeeded": True,
                }
            ],
            "skipped": [],
        },
        None,
    )

    assert len(client.posted) == 1
    body = client.posted[0]
    assert lookups == []
    assert "CodeBuild job" not in body
    assert "This apply ran on Lambda." in body
    assert "cannot be stopped" not in body


def test_notify_persists_lambda_executor_on_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[dict[str, Any]] = []

    def _record(**kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(notify_mod, "record_folder_submission_notification", _record)
    monkeypatch.setattr(
        "src.services.run_folder.publish_mutation_progress.publish_mutation_progress",
        lambda **_kwargs: {"updated": True},
    )

    notify_mod._notify_after_acceptance(
        event={"run_id": _RUN, "folder": _FOLDER, "action": "apply", "repo_name": "org/repo", "commit_hash": "a" * 40, "ssm_openci_tf_github_token": "/token"},
        lane_mode="apply",
        result={
            "exec_id": _EXEC,
            "attempt": 0,
            "execution_target": "lambda",
            "submitted_at": 1.0,
        },
    )

    assert recorded
    assert recorded[-1].get("execution_target") == "lambda"


def test_stopped_lambda_folder_has_no_codebuild_link(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_stopped_mutation_links import _Run

    run = _Run(monkeypatch)
    stored = run.store("apply", submitted=False)
    run.submissions["infra/vpc", 0] = {
        "folder": "infra/vpc",
        "account_id": stored.row()["account_id"],
        "execution_id": stored.execution_id,
        "execution_target": "lambda",
    }
    body = run.stop("apply")
    assert "CodeBuild job" not in body
    assert run.lookups == []
    assert re.search(r"Lambda", body)