# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dispatch harness traces apply routing through real engine adapters (offline)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from botocore.exceptions import ConnectionClosedError

from src.core.errors import BudgetUnmintableError, DeadlineExceededError, EngineAckError
from src.domain.deadlines import remaining_seconds
from src.domain.engine.execution_id import compose_execution_id
from src.platform.aws import engine as engine_adapter
from src.services.run_folder import prepare_and_submit as handler_mod
from src.services.run_folder import write_failure_manifest
from tests.helpers.config0_mutation_dispatch import (
    install_config0_dispatch_table,
    register_trusted_selection,
)
from tests.unit.test_install_apply_routing import _ApplyHarness, _register_pin


def _event_without_folder_execution_target(
    harness: _ApplyHarness, **kwargs: object
) -> dict[str, Any]:
    event = harness.event(**kwargs)
    config = dict(event["folder_config"])
    config.pop("execution_target", None)
    event["folder_config"] = config
    return event


@pytest.mark.parametrize(
    ("install_env", "expected_kind", "expected_target"),
    [
        ("config0-addon", "lambda", "lambda"),
        (None, "codebuild", "codebuild"),
    ],
)
def test_apply_absent_folder_execution_target_uses_install_mode_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    install_env: str | None,
    expected_kind: str,
    expected_target: str,
) -> None:
    table = None
    if install_env:
        monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", install_env)
        monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
        table = install_config0_dispatch_table(monkeypatch)
    else:
        monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = _event_without_folder_execution_target(harness)
    if table is not None:
        _register_pin(table, event, expected_target)
    result = handler_mod.handler(event, None)
    assert harness.submission_kind == expected_kind
    assert harness.payload["execution_target"] == expected_target
    assert result["execution_target"] == expected_target


def test_untrusted_event_fields_cannot_override_trusted_install_routing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event(execution_target="codebuild")
    event["execution_target"] = "codebuild"
    event["OPENCI_TF_INSTALL_MODE"] = "standalone"
    _register_pin(table, event, "lambda")
    result = handler_mod.handler(event, None)
    assert harness.submission_kind == "lambda"
    assert result["execution_target"] == "lambda"


def test_config0_apply_wires_lambda_invoke_transport_not_codebuild_sfn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    lambda_client = Mock()
    sfn_client = Mock()
    trigger_id = compose_execution_id("apply-run", "infra/app", 0)

    def invoke(**kwargs: object) -> dict[str, object]:
        payload = json.loads(kwargs["Payload"])
        assert payload["trigger_id"] == trigger_id
        assert payload["execution_target"] == "lambda"
        return {
            "Payload": io.BytesIO(
                json.dumps({"status": "ok", "trigger_id": trigger_id}).encode()
            )
        }

    lambda_client.invoke.side_effect = invoke
    monkeypatch.setattr(engine_adapter, "_lambda_client", lambda: lambda_client)
    monkeypatch.setattr(engine_adapter, "_stepfunctions_client", lambda: sfn_client)
    harness = _ApplyHarness(monkeypatch, tmp_path, stub_engine_submit=False)
    event = harness.event()
    _register_pin(table, event, "lambda")

    handler_mod.handler(event, None)
    lambda_client.invoke.assert_called_once()
    sfn_client.start_execution.assert_not_called()


def test_standalone_apply_wires_codebuild_sfn_transport_not_lambda_invoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    lambda_client = Mock()
    sfn_client = Mock()
    trigger_id = compose_execution_id("apply-run", "infra/app", 0)

    def start_execution(**kwargs: object) -> dict[str, str]:
        body = json.loads(str(kwargs["input"]))
        assert body["trigger_id"] == trigger_id
        assert body["execution_target"] == "codebuild"
        return {"executionArn": "arn:states:exec:cb"}

    sfn_client.start_execution.side_effect = start_execution
    monkeypatch.setattr(engine_adapter, "_lambda_client", lambda: lambda_client)
    monkeypatch.setattr(engine_adapter, "_stepfunctions_client", lambda: sfn_client)
    monkeypatch.setattr(
        handler_mod.engine, "resolve_codebuild_build_id", lambda *_a, **_k: None
    )
    harness = _ApplyHarness(monkeypatch, tmp_path, stub_engine_submit=False)

    handler_mod.handler(harness.event(), None)
    sfn_client.start_execution.assert_called_once()
    lambda_client.invoke.assert_not_called()


def test_apply_dispatch_preserves_pinned_plan_identity_in_package_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    captured: dict[str, object] = {}
    plan_sha = "c" * 64

    def capture_encrypt(plain: str, _key: str) -> str:
        captured["secrets"] = json.loads(Path(plain).read_text(encoding="utf-8"))
        out = tmp_path / "enc.json"
        out.write_text("cipher")
        return str(out)

    event = harness.event()
    event["folder_pin"]["plan_sha256"] = plan_sha
    event["folder_pin"]["source_run_id"] = "plan-run-77"
    monkeypatch.setattr(handler_mod.sops, "encrypt_file", capture_encrypt)

    handler_mod.handler(event, None)

    secrets = captured["secrets"]
    assert isinstance(secrets, dict)
    assert secrets.get("OPENCI_TF_PINNED_PLAN_SHA256") == plan_sha
    assert secrets.get("OPENCI_TF_SOURCE_PLAN_RUN_ID") == "plan-run-77"
    assert "plan.tfplan" in str(secrets.get("PINNED_PLAN_GET_URL", ""))
    assert harness.payload["trigger_id"] == compose_execution_id(
        "apply-run", "infra/app", 0
    )


def test_config0_lambda_worker_budget_refused_before_engine_invoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import time

    from src.domain.deadlines import format_deadline

    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "lambda")
    event["folder_config"]["timeout"] = 800
    event["budget"] = 940
    event["deadline_at"] = format_deadline(int(time.time()) + 875)
    invoked: list[dict[str, object]] = []

    def capture_init(_name: str, body: dict[str, object]) -> dict[str, str]:
        invoked.append(body)
        return {"status": "ok", "trigger_id": str(body["trigger_id"])}

    monkeypatch.setattr(handler_mod.engine, "invoke_init_job", capture_init)
    with pytest.raises(BudgetUnmintableError, match="worker timeout"):
        handler_mod.handler(event, None)
    assert invoked == []


def test_prepare_deadline_precheck_runs_after_upload_and_blocks_submit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    real_remaining = remaining_seconds
    saw_upload = False

    def budget_gate(deadline_at: str, *, cap_seconds: int | None = None, now=None) -> int:
        nonlocal saw_upload
        if saw_upload:
            raise DeadlineExceededError("deadline")
        return real_remaining(deadline_at, cap_seconds=cap_seconds, now=now)

    def mark_upload(path: str, *_, **__) -> None:
        nonlocal saw_upload
        saw_upload = True
        harness.tmp_path.joinpath("pkg.zip").write_bytes(Path(path).read_bytes())

    monkeypatch.setattr(handler_mod, "remaining_seconds", budget_gate)
    monkeypatch.setattr(handler_mod.s3, "upload_file", mark_upload)

    with pytest.raises(DeadlineExceededError, match="deadline"):
        handler_mod.handler(harness.event(), None)
    assert harness.submission_kind is None
    assert saw_upload is True


def test_lost_lambda_ack_after_upload_dispatches_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    _register_pin(table, event, "lambda")
    bodies: list[dict[str, Any]] = []

    def lost_ack(_name: str, body: dict[str, Any]) -> dict[str, str]:
        bodies.append(body)
        raise EngineAckError("engine submission outcome unknown")

    monkeypatch.setattr(handler_mod.engine, "invoke_init_job", lost_ack)

    with pytest.raises(EngineAckError, match="outcome unknown"):
        handler_mod.handler(event, None)
    assert len(bodies) == 1


def test_lambda_connection_closed_uses_single_invoke_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    client = Mock()
    client.invoke.side_effect = ConnectionClosedError(
        endpoint_url="https://lambda.invalid"
    )
    table = install_config0_dispatch_table(monkeypatch)
    monkeypatch.setattr(engine_adapter, "_lambda_client", lambda: client)
    harness = _ApplyHarness(monkeypatch, tmp_path, stub_engine_submit=False)
    event = harness.event()
    _register_pin(table, event, "lambda")

    with pytest.raises(ConnectionClosedError):
        handler_mod.handler(event, None)
    client.invoke.assert_called_once()


def test_worker_budget_rejection_surfaces_through_failure_manifest_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("TMP_BUCKET_NAME", "DONE_BUCKET_NAME", "PACKAGE_BUCKET_NAME"):
        monkeypatch.setenv(name, name.lower())
    monkeypatch.setenv("LANE_MODE", "apply")
    event = {
        "action": "apply",
        "run_id": "run",
        "folder": "infra/app",
        "repo_name": "org/repo",
        "commit_hash": "a" * 40,
        "account_id": "123456789012",
        "attempt": 0,
        "source_plan_run_id": "plan-run",
        "rules_commit": None,
        "rules_tree": None,
        "error": {
            "Error": "BudgetUnmintableError",
            "Cause": json.dumps(
                {
                    "errorMessage": "execution budget exceeds deployed worker timeout",
                    "errorType": "BudgetUnmintableError",
                }
            ),
        },
    }
    record = write_failure_manifest.build_failure(event, "2099-01-01T00:00:00Z")
    assert "worker timeout" in str(record.manifest.get("failure_reason", ""))


def test_config0_same_folder_different_plan_digests_can_dispatch_differently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    table = install_config0_dispatch_table(monkeypatch)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    lambda_event = harness.event()
    lambda_event["folder_pin"]["plan_sha256"] = "1" * 64
    register_trusted_selection(
        table,
        "settings",
        source_plan_run_id="plan-run",
        folder="infra/app",
        action="apply",
        plan_sha256="1" * 64,
        execution_target="lambda",
    )
    codebuild_event = harness.event()
    codebuild_event["folder_pin"]["plan_sha256"] = "2" * 64
    register_trusted_selection(
        table,
        "settings",
        source_plan_run_id="plan-run",
        folder="infra/app",
        action="apply",
        plan_sha256="2" * 64,
        execution_target="codebuild",
    )
    handler_mod.handler(lambda_event, None)
    assert harness.submission_kind == "lambda"
    harness.submission_kind = None
    handler_mod.handler(codebuild_event, None)
    assert harness.submission_kind == "codebuild"


def test_spoofed_folder_pin_account_mismatch_blocks_before_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("OPENCI_TF_INSTALL_MODE", raising=False)
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event()
    event["folder_pin"]["account_id"] = "999999999999"
    with pytest.raises(ValueError, match="folder_pin account_id"):
        handler_mod.handler(event, None)
    assert harness.submission_kind is None