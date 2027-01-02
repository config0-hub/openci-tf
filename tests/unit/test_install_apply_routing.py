# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mutation dispatch: standalone CodeBuild; Config0 reads trusted settings per plan."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.core.errors import BudgetUnmintableError
from src.domain.deadlines import format_deadline
from src.services.run_folder import prepare_and_submit as mod
from tests.helpers.config0_mutation_dispatch import (
    install_config0_dispatch_table,
    register_trusted_selection,
)
from tests.helpers.frozen_account import apply_prepare_handler_env, frozen_account_fields


class _ApplyHarness:
    """Drive prepare_and_submit for apply with fakes; records which engine path ran."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        lane_mode: str = "apply",
        stub_engine_submit: bool = True,
    ) -> None:
        self.tmp_path = tmp_path
        self.clone = tmp_path / "clone"
        self.clone.mkdir()
        (self.clone / "infra" / "app").mkdir(parents=True)
        (self.clone / "infra" / "app" / "main.tf").write_text('terraform {}')
        self.payload: dict[str, Any] = {}
        self.submission_kind: str | None = None
        apply_prepare_handler_env(monkeypatch)
        for name in ("PACKAGE", "DONE", "TMP"):
            monkeypatch.setenv(f"{name}_BUCKET_NAME", name.lower())
        monkeypatch.setenv("KMS_KEY_ARN", "kms")
        monkeypatch.setenv("ENGINE_INIT_LAMBDA_NAME", "engine-init")
        monkeypatch.setenv("ENGINE_CODEBUILD_STATE_MACHINE_ARN", "arn:states:codebuild-sfn")
        monkeypatch.setenv("LANE_MODE", lane_mode)
        monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)

        def encrypt(plain: str, _key: str) -> str:
            encrypted = tmp_path / "enc.json"
            encrypted.write_text("cipher")
            return str(encrypted)

        monkeypatch.setattr(mod.boto3, "Session", lambda: SimpleNamespace(get_credentials=lambda: None))
        monkeypatch.setattr(
            mod.sts,
            "assume_role",
            lambda *_, **__: {"AWS_ACCESS_KEY_ID": "target"},
        )
        monkeypatch.setattr(mod.sops, "encrypt_file", encrypt)
        monkeypatch.setattr(mod, "shallow_clone", lambda *_, **__: str(self.clone))
        monkeypatch.setattr(mod, "cleanup_clone", lambda _: None)
        monkeypatch.setattr(mod, "get_github_token", lambda _: "token")
        monkeypatch.setattr(mod, "_notify_after_acceptance", lambda **_: {})
        monkeypatch.setattr(mod.s3, "presign_get", lambda _b, key, *_, **__: f"get:{key}")
        monkeypatch.setattr(mod.s3, "presign_put", lambda _b, key, *_, **__: f"put:{key}")
        monkeypatch.setattr(mod.s3, "head_object", lambda *_, **__: None)
        monkeypatch.setattr(
            mod.s3,
            "upload_file",
            lambda path, *_, **__: shutil.copy(path, tmp_path / "pkg.zip"),
        )

        def capture_init(_name: str, body: dict[str, Any]) -> dict[str, str]:
            self.submission_kind = "lambda"
            self.payload = body
            return {"status": "ok", "trigger_id": body["trigger_id"]}

        def capture_codebuild(_arn: str, body: dict[str, Any]) -> dict[str, str]:
            self.submission_kind = "codebuild"
            self.payload = body
            return {
                "status": "ok",
                "trigger_id": body["trigger_id"],
                "engine_execution_arn": "arn:execution:cb",
            }

        if stub_engine_submit:
            monkeypatch.setattr(mod.engine, "invoke_init_job", capture_init)
            monkeypatch.setattr(mod.engine, "start_codebuild_execution", capture_codebuild)

    def event(
        self, *, execution_target: str = "lambda", action: str = "apply"
    ) -> dict[str, Any]:
        plan_artifact = (
            "destroy.plan.tfplan" if action == "destroy" else "plan.tfplan"
        )
        pin = {
            "account_id": frozen_account_fields()["account_id"],
            "tf_runtime": "tofu:1.10.6",
            "source_run_id": "plan-run",
            "plan_sha256": "a" * 64,
            "plan_artifact_name": plan_artifact,
        }
        return {
            "action": action,
            "run_id": "apply-run",
            "folder": "infra/app",
            "budget": 600,
            "deadline_at": "2099-06-01T00:10:00Z",
            "attempt": 0,
            "upstream_urls": {
                "tofu": "https://tofu",
                "tfsec": "https://tfsec",
                "infracost": "https://infracost",
            },
            "folder_config": {
                "account_alias": "target",
                "execution_target": execution_target,
                "timeout": 300,
            },
            "folder_pin": pin,
            "git_url": "https://github.com/org/repo.git",
            "repo_name": "org/repo",
            "commit_hash": "b" * 40,
            "ssm_openci_tf_github_token": "/token",
            "ssm_infracost_api_key": "",
            "rules_commit": None,
            "rules_tree": None,
            **frozen_account_fields(poweruser_role_name="power"),
        }


def _register_pin(table, event: dict[str, Any], target: str) -> None:
    pin = event["folder_pin"]
    register_trusted_selection(
        table,
        "settings",
        source_plan_run_id=str(pin["source_run_id"]),
        folder=str(event["folder"]),
        action=str(event["action"]),
        plan_sha256=str(pin["plan_sha256"]),
        execution_target=target,
    )


@pytest.mark.parametrize("folder_target", ["lambda", "codebuild"])
def test_config0_apply_honors_trusted_selection_not_folder_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, folder_target: str
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event(execution_target=folder_target)
    _register_pin(table, event, "lambda")
    result = mod.handler(event, None)
    assert harness.submission_kind == "lambda"
    assert harness.payload["execution_target"] == "lambda"
    assert result["execution_target"] == "lambda"


def test_config0_apply_codebuild_selection_even_when_lambda_would_fit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event(execution_target="lambda")
    _register_pin(table, event, "codebuild")
    result = mod.handler(event, None)
    assert harness.submission_kind == "codebuild"
    assert result["execution_target"] == "codebuild"


@pytest.mark.parametrize("folder_target", ["lambda", "codebuild"])
def test_standalone_apply_uses_codebuild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, folder_target: str
) -> None:
    monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    result = mod.handler(harness.event(execution_target=folder_target), None)
    assert harness.submission_kind == "codebuild"
    assert harness.payload["execution_target"] == "codebuild"
    assert result["execution_target"] == "codebuild"


def test_config0_destroy_lambda_when_settings_select_lambda(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path, lane_mode="destroy")
    event = harness.event(action="destroy")
    _register_pin(table, event, "lambda")
    result = mod.handler(event, None)
    assert harness.submission_kind == "lambda"
    assert result["execution_target"] == "lambda"


def test_config0_destroy_codebuild_when_settings_select_codebuild(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path, lane_mode="destroy")
    event = harness.event(action="destroy")
    _register_pin(table, event, "codebuild")
    result = mod.handler(event, None)
    assert harness.submission_kind == "codebuild"
    assert result["execution_target"] == "codebuild"


def test_config0_apply_refuses_without_trusted_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="trusted Config0 executor selection"):
        mod.handler(harness.event(), None)
    assert harness.submission_kind is None


def test_config0_apply_refuses_stale_plan_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    register_trusted_selection(
        table,
        "settings",
        source_plan_run_id="plan-run",
        folder="infra/app",
        action="apply",
        plan_sha256="b" * 64,
        execution_target="lambda",
    )
    with pytest.raises(ValueError, match="trusted Config0 executor selection"):
        mod.handler(event, None)


def test_config0_apply_rejects_missing_worker_timeout_when_lambda_chosen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.delenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", raising=False)
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "lambda")
    with pytest.raises(ValueError, match="OPENCI_TF_WORKER_TIMEOUT_SECONDS"):
        mod.handler(event, None)


def test_config0_apply_rejects_budget_above_worker_timeout_for_lambda(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "120")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "lambda")
    event["budget"] = 900
    with pytest.raises(BudgetUnmintableError, match="worker timeout"):
        mod.handler(event, None)


def _budget_repro_event(
    harness: _ApplyHarness,
    table,
    *,
    action: str = "apply",
) -> dict[str, Any]:
    """Reviewer BUDGET repro: 800s folder, 940 budget, 875s remaining, worker max 900."""
    event = harness.event(action=action)
    _register_pin(table, event, "lambda")
    event["folder_config"]["timeout"] = 800
    event["budget"] = 940
    event["deadline_at"] = format_deadline(int(time.time()) + 875)
    return event


@pytest.mark.parametrize("action,lane_mode", [("apply", "apply"), ("destroy", "destroy")])
def test_config0_lambda_rejects_when_full_budget_exceeds_worker_despite_remaining_cap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    action: str,
    lane_mode: str,
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path, lane_mode=lane_mode)
    event = _budget_repro_event(harness, table, action=action)
    with pytest.raises(BudgetUnmintableError, match="worker timeout"):
        mod.handler(event, None)
    assert harness.submission_kind is None


def test_config0_apply_lambda_succeeds_when_requested_budget_exactly_fits_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "lambda")
    event["budget"] = 900
    result = mod.handler(event, None)
    assert harness.submission_kind == "lambda"
    assert harness.payload["timeout_seconds"] == 900
    assert result["execution_target"] == "lambda"


def test_config0_codebuild_still_submits_when_requested_budget_exceeds_worker_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "codebuild")
    event["budget"] = 940
    event["deadline_at"] = format_deadline(int(time.time()) + 875)
    result = mod.handler(event, None)
    assert harness.submission_kind == "codebuild"
    assert harness.payload["timeout_seconds"] == 875
    assert result["execution_target"] == "codebuild"


def test_invalid_install_mode_fails_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "enterprise")
    harness = _ApplyHarness(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="OPENCI_TF_INSTALL_MODE"):
        mod.handler(harness.event(), None)