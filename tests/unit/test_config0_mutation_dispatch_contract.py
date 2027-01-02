# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Production dynamo reader + Config0 writer contract (synthetic DynamoDB only)."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.platform.aws import dynamo
from src.services.run_folder import prepare_and_submit as prepare_handler
from tests.helpers.synthetic_settings_dynamodb import (
    _ConditionalCheckFailed,
    config0_writer_put_selection,
    install_synthetic_settings_dynamodb,
    register_trusted_selection,
)
from tests.unit.test_install_apply_routing import _ApplyHarness

_UNIT_SEP = "\x1f"
_DISPATCH_PK = "config0_mutation_dispatch"


def test_sk_uses_unit_separator_byte_not_printable_slash() -> None:
    sk = dynamo.config0_mutation_dispatch_sk(
        source_plan_run_id="run-1",
        folder="infra/app",
        action="apply",
        plan_sha256="a" * 64,
    )
    assert _UNIT_SEP in sk
    assert "/" not in sk.split(_UNIT_SEP, 1)[0]
    parts = sk.split(_UNIT_SEP)
    assert parts == ["run-1", "infra/app", "apply", "a" * 64]


def test_plan_sha256_must_be_lowercase_hex() -> None:
    with pytest.raises(ValueError, match="plan_sha256"):
        dynamo.config0_mutation_dispatch_sk(
            source_plan_run_id="run",
            folder="f",
            action="apply",
            plan_sha256=("A" * 64),
        )


@pytest.mark.parametrize(
    ("project", "settings_env", "expected_table"),
    [
        ("openci-tf", None, "openci-tf-settings"),
        ("my-tenant", "custom-settings", "custom-settings"),
    ],
)
def test_reader_resolves_settings_table_name_like_prepare_lambda(
    monkeypatch: pytest.MonkeyPatch,
    project: str,
    settings_env: str | None,
    expected_table: str,
) -> None:
    store = install_synthetic_settings_dynamodb(
        monkeypatch, project_name=project, settings_table_name=settings_env
    )
    digest = "b" * 64
    config0_writer_put_selection(
        store,
        expected_table,
        source_plan_run_id="plan",
        folder="infra/app",
        action="apply",
        plan_sha256=digest,
        execution_target="lambda",
    )
    assert (
        dynamo.get_config0_mutation_execution_target(
            source_plan_run_id="plan",
            folder="infra/app",
            action="apply",
            plan_sha256=digest,
        )
        == "lambda"
    )
    assert store.get_item_calls[-1] == (
        expected_table,
        {"pk": _DISPATCH_PK, "sk": dynamo.config0_mutation_dispatch_sk(
            source_plan_run_id="plan",
            folder="infra/app",
            action="apply",
            plan_sha256=digest,
        )},
    )


@pytest.mark.parametrize(
    ("action", "target"),
    [
        ("apply", "lambda"),
        ("apply", "codebuild"),
        ("destroy", "lambda"),
        ("destroy", "codebuild"),
    ],
)
def test_writer_then_production_reader_returns_exact_executor(
    monkeypatch: pytest.MonkeyPatch, action: str, target: str
) -> None:
    store = install_synthetic_settings_dynamodb(monkeypatch, settings_table_name="settings")
    digest = "c" * 64
    config0_writer_put_selection(
        store,
        "settings",
        source_plan_run_id="src-plan",
        folder="infra/net",
        action=action,
        plan_sha256=digest,
        execution_target=target,
    )
    assert (
        dynamo.get_config0_mutation_execution_target(
            source_plan_run_id="src-plan",
            folder="infra/net",
            action=action,
            plan_sha256=digest,
        )
        == target
    )


def test_writer_immutability_rejects_duplicate_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = install_synthetic_settings_dynamodb(monkeypatch, settings_table_name="settings")
    kwargs = dict(
        source_plan_run_id="plan",
        folder="infra/app",
        action="apply",
        plan_sha256="d" * 64,
        execution_target="lambda",
    )
    config0_writer_put_selection(store, "settings", **kwargs)
    second = {**kwargs, "execution_target": "codebuild"}
    with pytest.raises(_ConditionalCheckFailed):
        config0_writer_put_selection(store, "settings", **second)


def test_reader_refuses_missing_absent_malformed_and_digest_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = install_synthetic_settings_dynamodb(monkeypatch, settings_table_name="settings")
    base = dict(
        source_plan_run_id="plan-run",
        folder="infra/app",
        action="apply",
        plan_sha256="e" * 64,
    )
    with pytest.raises(ValueError, match="no trusted Config0 executor selection"):
        dynamo.get_config0_mutation_execution_target(**base)

    wrong_sk = dynamo.config0_mutation_dispatch_sk(
        **{**base, "plan_sha256": "f" * 64}
    )
    store.tables["settings"][(_DISPATCH_PK, wrong_sk)] = {
        "pk": _DISPATCH_PK,
        "sk": wrong_sk,
        "plan_sha256": "f" * 64,
        "execution_target": "lambda",
    }
    with pytest.raises(ValueError, match="no trusted Config0 executor selection"):
        dynamo.get_config0_mutation_execution_target(**base)

    sk = dynamo.config0_mutation_dispatch_sk(**base)
    store.tables["settings"][(_DISPATCH_PK, sk)] = {
        "pk": _DISPATCH_PK,
        "sk": sk,
        "plan_sha256": "f" * 64,
        "execution_target": "lambda",
    }
    with pytest.raises(ValueError, match="digest mismatch"):
        dynamo.get_config0_mutation_execution_target(**base)

    store.tables["settings"][(_DISPATCH_PK, sk)] = {
        "pk": _DISPATCH_PK,
        "sk": sk,
        "plan_sha256": base["plan_sha256"],
        "execution_target": "ecs",
    }
    with pytest.raises(ValueError, match="malformed"):
        dynamo.get_config0_mutation_execution_target(**base)


def test_prepare_iam_allows_getitem_on_project_settings_table() -> None:
    iam = Path("infra/deploy/modules/run_folder/iam.tf").read_text(encoding="utf-8")
    prepare_block = iam.split('resource "aws_iam_role_policy" "prepare"', 1)[1]
    assert "dynamodb:GetItem" in prepare_block
    assert "${var.project_name}-settings" in prepare_block
    assert "prepare-and-submit" in iam


def test_prepare_lambda_env_wires_worker_timeout_for_integrated_mutations() -> None:
    lambdas = Path("infra/deploy/modules/run_folder/lambdas.tf").read_text(encoding="utf-8")
    assert "OPENCI_TF_WORKER_TIMEOUT_SECONDS" in lambdas
    assert "local.integrated_mutation" in lambdas
    assert "OPENCI_TF_INSTALL_MODE" in lambdas
    assert "SETTINGS_TABLE_NAME" not in lambdas


def test_handler_uses_production_reader_and_exact_get_item_keys_before_submit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    monkeypatch.setenv("OPENCI_TF_WORKER_TIMEOUT_SECONDS", "900")
    store = install_synthetic_settings_dynamodb(
        monkeypatch, settings_table_name="tenant-settings", project_name="tenant"
    )
    harness = _ApplyHarness(monkeypatch, tmp_path)
    event = harness.event(execution_target="codebuild")
    pin = event["folder_pin"]
    register_trusted_selection(
        store,
        "tenant-settings",
        source_plan_run_id=str(pin["source_run_id"]),
        folder=str(event["folder"]),
        action="apply",
        plan_sha256=str(pin["plan_sha256"]),
        execution_target="lambda",
    )
    store.get_item_calls.clear()
    result = prepare_handler.handler(event, None)
    assert harness.submission_kind == "lambda"
    assert result["execution_target"] == "lambda"
    assert len(store.get_item_calls) == 1
    table_name, key = store.get_item_calls[0]
    assert table_name == "tenant-settings"
    assert key["pk"] == _DISPATCH_PK
    assert key["sk"] == dynamo.config0_mutation_dispatch_sk(
        source_plan_run_id=str(pin["source_run_id"]),
        folder=str(event["folder"]),
        action="apply",
        plan_sha256=str(pin["plan_sha256"]),
    )


def test_handler_refuses_before_engine_when_reader_would_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENCI_TF_INSTALL_MODE", "config0-addon")
    install_synthetic_settings_dynamodb(monkeypatch, settings_table_name="settings")
    harness = _ApplyHarness(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="trusted Config0 executor selection"):
        prepare_handler.handler(harness.event(), None)
    assert harness.submission_kind is None