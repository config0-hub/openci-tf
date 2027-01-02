# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deployment wiring: install mode and dual engine paths for integrated mutations."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.iam_policy_evaluator import evaluate_inline_policy
from tests.unit.test_controller_credential_access import _BUCKETS, _HUB, _REGION, _STATE_MACHINE

pytest_plugins = ["tests.unit.test_controller_credential_access"]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUN_FOLDER_MAIN = _REPO_ROOT / "infra/deploy/modules/run_folder/main.tf"
_RUN_FOLDER_LAMBDAS = _REPO_ROOT / "infra/deploy/modules/run_folder/lambdas.tf"
_DEPLOY_MAIN = _REPO_ROOT / "infra/deploy/main.tf"
_DEPLOY_DATA = _REPO_ROOT / "infra/deploy/data.tf"

_INIT_ARN = f"arn:aws:lambda:{_REGION}:{_HUB}:function:config0-engine-init-job"
_WORKER_ARN = f"arn:aws:lambda:{_REGION}:{_HUB}:function:config0-engine-worker"
_CODEBUILD_SFN = f"{_STATE_MACHINE}:config0-engine-codebuild"
_SHARED_RENDER_VARS = {
    **_BUCKETS,
    "ecr_image_uri": f"{_HUB}.dkr.ecr.{_REGION}.amazonaws.com/openci-tf@sha256:0",
    "kms_key_arn": f"arn:aws:kms:{_REGION}:{_HUB}:key/foundation",
    "project_name": "openci-tf",
    "tags": {},
    "engine_init_lambda_arn": _INIT_ARN,
    "engine_init_lambda_name": "config0-engine-init-job",
    "engine_codebuild_state_machine_arn": _CODEBUILD_SFN,
    "engine_codebuild_project_name": "config0-engine-worker",
}


def _prepare_policy(render, install_mode: str, lane: str = "apply") -> dict:
    policies = render(
        "deploy/modules/run_folder",
        {**_SHARED_RENDER_VARS, "lane": lane, "install_mode": install_mode},
    )
    return policies["aws_iam_role_policy.prepare"]


def _poll_done_policy(render, install_mode: str, lane: str = "apply") -> dict:
    policies = render(
        "deploy/modules/run_folder",
        {**_SHARED_RENDER_VARS, "lane": lane, "install_mode": install_mode},
    )
    return policies["aws_iam_role_policy.poll_done"]


def _assert_codebuild_prepare_allowed(policy: dict) -> None:
    assert evaluate_inline_policy(policy, action="states:StartExecution", resource=_CODEBUILD_SFN)
    assert evaluate_inline_policy(
        policy,
        action="codebuild:BatchGetBuilds",
        resource=f"arn:aws:codebuild:{_REGION}:{_HUB}:project/config0-engine-worker",
    )


def _assert_init_prepare_allowed(policy: dict) -> None:
    assert evaluate_inline_policy(policy, action="lambda:InvokeFunction", resource=_INIT_ARN)
    assert not evaluate_inline_policy(policy, action="lambda:InvokeFunction", resource=_WORKER_ARN)


def test_deploy_integrated_mutation_modules_thread_install_mode_and_worker_timeout():
    main = _DEPLOY_MAIN.read_text(encoding="utf-8")
    for module_name in ("run_folder_apply", "run_folder_destroy"):
        block = main.split(f'module "{module_name}"', 1)[1].split("module ", 1)[0]
        assert "install_mode" in block
        assert "engine_worker_timeout_seconds" in block


def test_deploy_data_source_reads_engine_worker_timeout():
    data = _DEPLOY_DATA.read_text(encoding="utf-8")
    assert 'data "aws_lambda_function" "engine_worker"' in data
    assert "${local.engine_name}-worker" in data


def test_run_folder_locals_expose_integrated_mutation_without_deploy_time_routing():
    main = _RUN_FOLDER_MAIN.read_text(encoding="utf-8")
    assert "integrated_mutation" in main
    assert "apply_routes_through_engine_init" not in main
    assert "mutation_submits_codebuild" not in main


def test_mutation_prepare_lambda_env_threads_install_mode_on_apply_and_destroy():
    lambdas = _RUN_FOLDER_LAMBDAS.read_text(encoding="utf-8")
    assert "OPENCI_TF_INSTALL_MODE" in lambdas
    assert "OPENCI_TF_WORKER_TIMEOUT_SECONDS" in lambdas
    assert "prepare-and-submit" in lambdas
    assert 'contains(["apply", "destroy"], var.lane)' in lambdas


@pytest.mark.parametrize("lane", ["apply", "destroy"])
def test_standalone_mutation_prepare_is_codebuild_only(render, lane: str):
    policy = _prepare_policy(render, "standalone", lane=lane)
    _assert_codebuild_prepare_allowed(policy)
    assert not evaluate_inline_policy(policy, action="lambda:InvokeFunction", resource=_INIT_ARN)


@pytest.mark.parametrize("lane", ["apply", "destroy"])
def test_integrated_mutation_prepare_allows_both_engine_paths(render, lane: str):
    policy = _prepare_policy(render, "config0-addon", lane=lane)
    _assert_codebuild_prepare_allowed(policy)
    _assert_init_prepare_allowed(policy)


@pytest.mark.parametrize("lane", ["apply", "destroy"])
def test_integrated_mutation_poll_done_can_read_codebuild_progress(render, lane: str):
    policy = _poll_done_policy(render, "config0-addon", lane=lane)
    assert evaluate_inline_policy(
        policy,
        action="codebuild:BatchGetBuilds",
        resource=f"arn:aws:codebuild:{_REGION}:{_HUB}:project/config0-engine-worker",
    )


def test_read_prepare_invokes_engine_init_not_codebuild(render):
    policy = _prepare_policy(render, "standalone", lane="read")
    _assert_init_prepare_allowed(policy)
    assert not evaluate_inline_policy(policy, action="states:StartExecution", resource=_CODEBUILD_SFN)