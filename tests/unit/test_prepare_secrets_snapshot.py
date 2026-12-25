# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The full secrets of one prepared folder, and the registry reads it takes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.domain.engine import run_artifact_layout
from src.platform.aws import run_registry
from src.services.run_folder import prepare_and_submit as prepare_handler
from src.services.run_folder import secrets as run_folder_secrets
from tests.helpers.frozen_account import apply_prepare_handler_env, frozen_account_fields

RUN_ID = "1786799413753.ce05146a"
SOURCE_RUN_ID = "1786799400000.0a1b2c3d"
PLAN_ARTIFACT = {"apply": "plan.tfplan", "destroy": "destroy.plan.tfplan"}

# Every key of the prepared run sits under one of these, by the type of the run.
EXECUTION = f"openci-tf/org/repo/pr-17/executions/{RUN_ID}"
PLAN = f"{EXECUTION}/plan/infra/vpc/"
REPORT = f"{EXECUTION}/report/infra/vpc/"
APPLY = f"{EXECUTION}/apply/infra/vpc/"
DESTROY = f"{EXECUTION}/destroy/infra/vpc/"

EXPECTED_SECRETS = {
    "plan": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "PLAN_BINARY_PUT_URL": f"PUT tmp {PLAN}tf/plan.tfplan 900 None",
        "PLAN_SHA256_PUT_URL": f"PUT tmp {PLAN}tf/plan.tfplan.sha256 900 None",
        "PLAN_METADATA_PUT_URL": f"PUT tmp {PLAN}tf/plan-metadata.json 900 None",
        "OPENCI_TF_PLAN_S3_URI": f"s3://tmp/{PLAN}tf/plan.tfplan",
        "OPENCI_TF_PLAN_SHA256_S3_URI": f"s3://tmp/{PLAN}tf/plan.tfplan.sha256",
        "OPENCI_TF_PLAN_METADATA_S3_URI": f"s3://tmp/{PLAN}tf/plan-metadata.json",
        "OPENCI_TF_PLAN_EXPIRES_AFTER_DAYS": "1",
        "OPENCI_TF_REPO_NAME": "org/repo",
        "OPENCI_TF_RUN_ID": RUN_ID,
        "OPENCI_TF_PINNED_SHA": "a" * 40,
        "OPENCI_TF_ACCOUNT_ID": "123456789012",
        "OPENCI_TF_FOLDER": "infra/vpc",
        "OPENCI_TF_ACTION": "plan",
        "OPENCI_TF_TF_RUNTIME": "tofu:1.10.6",
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {PLAN}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {PLAN}validate.out 900 None",
        "ARTIFACT_PUT_URL_TF_PLAN_OUT": f"PUT tmp {PLAN}tf/plan.out 900 None",
        "ARTIFACT_PUT_URL_DRIFT_JSON": f"PUT tmp {PLAN}drift.json 900 None",
        "ARTIFACT_PUT_URL_TFSEC_JSON": f"PUT tmp {PLAN}tfsec.json 900 None",
        "ARTIFACT_PUT_URL_TFSEC_OUTPUT": f"PUT tmp {PLAN}tfsec.output 900 None",
        "ARTIFACT_PUT_URL_INFRACOST_JSON": f"PUT tmp {PLAN}infracost.json 900 None",
        "ARTIFACT_PUT_URL_INFRACOST_OUTPUT": f"PUT tmp {PLAN}infracost.output 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "CACHE_GET_URL_TFSEC_1_28_10": "GET packages cache/tfsec/1.28.10 900",
        "CACHE_PUT_URL_TFSEC_1_28_10": "PUT packages cache/tfsec/1.28.10 900 application/octet-stream",
        "UPSTREAM_URL_TFSEC_1_28_10": "https://tfsec",
        "CACHE_GET_URL_INFRACOST_0_10_39": "GET packages cache/infracost/0.10.39 900",
        "CACHE_PUT_URL_INFRACOST_0_10_39": "PUT packages cache/infracost/0.10.39 900 application/octet-stream",
        "UPSTREAM_URL_INFRACOST_0_10_39": "https://infracost",
        "AWS_ACCESS_KEY_ID": "target",
        "INFRACOST_API_KEY": "key from /openci-tf/infracost/key",
    },
    "drift": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {PLAN}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {PLAN}validate.out 900 None",
        "ARTIFACT_PUT_URL_TF_PLAN_OUT": f"PUT tmp {PLAN}tf/plan.out 900 None",
        "ARTIFACT_PUT_URL_DRIFT_JSON": f"PUT tmp {PLAN}drift.json 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "AWS_ACCESS_KEY_ID": "target",
    },
    "report": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "PLAN_BINARY_PUT_URL": f"PUT tmp {REPORT}tf/plan.tfplan 900 None",
        "PLAN_SHA256_PUT_URL": f"PUT tmp {REPORT}tf/plan.tfplan.sha256 900 None",
        "PLAN_METADATA_PUT_URL": f"PUT tmp {REPORT}tf/plan-metadata.json 900 None",
        "OPENCI_TF_PLAN_S3_URI": f"s3://tmp/{REPORT}tf/plan.tfplan",
        "OPENCI_TF_PLAN_SHA256_S3_URI": f"s3://tmp/{REPORT}tf/plan.tfplan.sha256",
        "OPENCI_TF_PLAN_METADATA_S3_URI": f"s3://tmp/{REPORT}tf/plan-metadata.json",
        "OPENCI_TF_PLAN_EXPIRES_AFTER_DAYS": "1",
        "OPENCI_TF_REPO_NAME": "org/repo",
        "OPENCI_TF_RUN_ID": RUN_ID,
        "OPENCI_TF_PINNED_SHA": "a" * 40,
        "OPENCI_TF_ACCOUNT_ID": "123456789012",
        "OPENCI_TF_FOLDER": "infra/vpc",
        "OPENCI_TF_ACTION": "report",
        "OPENCI_TF_TF_RUNTIME": "tofu:1.10.6",
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {REPORT}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {REPORT}validate.out 900 None",
        "ARTIFACT_PUT_URL_TF_PLAN_OUT": f"PUT tmp {REPORT}tf/plan.out 900 None",
        "ARTIFACT_PUT_URL_DRIFT_JSON": f"PUT tmp {REPORT}drift.json 900 None",
        "ARTIFACT_PUT_URL_TFSEC_JSON": f"PUT tmp {REPORT}tfsec.json 900 None",
        "ARTIFACT_PUT_URL_TFSEC_OUTPUT": f"PUT tmp {REPORT}tfsec.output 900 None",
        "ARTIFACT_PUT_URL_INFRACOST_JSON": f"PUT tmp {REPORT}infracost.json 900 None",
        "ARTIFACT_PUT_URL_INFRACOST_OUTPUT": f"PUT tmp {REPORT}infracost.output 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "CACHE_GET_URL_TFSEC_1_28_10": "GET packages cache/tfsec/1.28.10 900",
        "CACHE_PUT_URL_TFSEC_1_28_10": "PUT packages cache/tfsec/1.28.10 900 application/octet-stream",
        "UPSTREAM_URL_TFSEC_1_28_10": "https://tfsec",
        "CACHE_GET_URL_INFRACOST_0_10_39": "GET packages cache/infracost/0.10.39 900",
        "CACHE_PUT_URL_INFRACOST_0_10_39": "PUT packages cache/infracost/0.10.39 900 application/octet-stream",
        "UPSTREAM_URL_INFRACOST_0_10_39": "https://infracost",
        "AWS_ACCESS_KEY_ID": "target",
        "INFRACOST_API_KEY": "key from /openci-tf/infracost/key",
    },
    "plan_destroy": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "DESTROY_PLAN_BINARY_PUT_URL": f"PUT tmp {DESTROY}tf/destroy.plan.tfplan 900 None",
        "DESTROY_PLAN_SHA256_PUT_URL": f"PUT tmp {DESTROY}tf/destroy.plan.tfplan.sha256 900 None",
        "DESTROY_PLAN_METADATA_PUT_URL": f"PUT tmp {DESTROY}tf/destroy-plan-metadata.json 900 None",
        "OPENCI_TF_DESTROY_PLAN_S3_URI": f"s3://tmp/{DESTROY}tf/destroy.plan.tfplan",
        "OPENCI_TF_DESTROY_PLAN_SHA256_S3_URI": f"s3://tmp/{DESTROY}tf/destroy.plan.tfplan.sha256",
        "OPENCI_TF_DESTROY_PLAN_METADATA_S3_URI": f"s3://tmp/{DESTROY}tf/destroy-plan-metadata.json",
        "OPENCI_TF_PLAN_EXPIRES_AFTER_DAYS": "1",
        "OPENCI_TF_REPO_NAME": "org/repo",
        "OPENCI_TF_RUN_ID": RUN_ID,
        "OPENCI_TF_PINNED_SHA": "a" * 40,
        "OPENCI_TF_ACCOUNT_ID": "123456789012",
        "OPENCI_TF_FOLDER": "infra/vpc",
        "OPENCI_TF_ACTION": "plan_destroy",
        "OPENCI_TF_TF_RUNTIME": "tofu:1.10.6",
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {DESTROY}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {DESTROY}validate.out 900 None",
        "ARTIFACT_PUT_URL_DESTROY_PLAN_OUT": f"PUT tmp {DESTROY}destroy.plan.out 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "AWS_ACCESS_KEY_ID": "target",
    },
    "apply": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "PINNED_PLAN_GET_URL": f"GET tmp openci-tf/org/repo/pr-17/executions/{SOURCE_RUN_ID}/plan/infra/vpc/tf/plan.tfplan 900",
        "OPENCI_TF_PINNED_PLAN_SHA256": "b" * 64,
        "OPENCI_TF_PLAN_ARTIFACT_NAME": "plan.tfplan",
        "OPENCI_TF_SOURCE_PLAN_RUN_ID": SOURCE_RUN_ID,
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {APPLY}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {APPLY}validate.out 900 None",
        "ARTIFACT_PUT_URL_PLAN_SHOW_OUT": f"PUT tmp {APPLY}plan-show.out 900 None",
        "ARTIFACT_PUT_URL_APPLY_OUT": f"PUT tmp {APPLY}apply.out 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "AWS_ACCESS_KEY_ID": "target",
    },
    "destroy": {
        "ARTIFACTS_DIR": "/tmp/artifacts",
        "PINNED_PLAN_GET_URL": f"GET tmp openci-tf/org/repo/pr-17/executions/{SOURCE_RUN_ID}/destroy/infra/vpc/tf/destroy.plan.tfplan 900",
        "OPENCI_TF_PINNED_PLAN_SHA256": "b" * 64,
        "OPENCI_TF_PLAN_ARTIFACT_NAME": "destroy.plan.tfplan",
        "OPENCI_TF_SOURCE_PLAN_RUN_ID": SOURCE_RUN_ID,
        "ARTIFACT_PUT_URL_INIT_OUT": f"PUT tmp {DESTROY}init.out 900 None",
        "ARTIFACT_PUT_URL_VALIDATE_OUT": f"PUT tmp {DESTROY}validate.out 900 None",
        "ARTIFACT_PUT_URL_PLAN_SHOW_OUT": f"PUT tmp {DESTROY}plan-show.out 900 None",
        "ARTIFACT_PUT_URL_DESTROY_OUT": f"PUT tmp {DESTROY}destroy.out 900 None",
        "CACHE_GET_URL_TOFU_1_10_6": "GET packages cache/tofu/1.10.6 900",
        "CACHE_PUT_URL_TOFU_1_10_6": "PUT packages cache/tofu/1.10.6 900 application/octet-stream",
        "UPSTREAM_URL_TOFU_1_10_6": "https://tofu",
        "AWS_ACCESS_KEY_ID": "target",
    },
}


def _prepare(monkeypatch, tmp_path, action):
    """Run the handler for one PR folder. Return the plaintext secrets and the run ids read."""
    for name, value in {
        "PACKAGE_BUCKET_NAME": "packages",
        "DONE_BUCKET_NAME": "done",
        "TMP_BUCKET_NAME": "tmp",
        "KMS_KEY_ARN": "kms",
        "ENGINE_INIT_LAMBDA_NAME": "engine",
        "ENGINE_CODEBUILD_STATE_MACHINE_ARN": "arn:codebuild",
        "RUN_REGISTRY_TABLE_NAME": "registry",
        "LANE_MODE": action if action in PLAN_ARTIFACT else "read",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PLAN_RETENTION_DAYS", raising=False)
    apply_prepare_handler_env(monkeypatch)
    clone = tmp_path / "clone"
    clone.mkdir()
    archive = tmp_path / "package.zip"
    archive.write_bytes(b"zip")
    captured: list[dict[str, str]] = []
    runs_read: list[str] = []

    def encrypt(plain, _kms_key_arn):
        captured.append(json.loads(Path(plain).read_text()))
        encrypted = Path(f"{plain}.enc")
        encrypted.write_text("encrypted")
        return str(encrypted)

    def get_run(run_id):
        runs_read.append(run_id)
        return {"notification_target": {"type": "github_pr", "pr_number": 17}}

    def presign_put(bucket, key, expires_in, *, content_type=None):
        return f"PUT {bucket} {key} {expires_in} {content_type}"

    monkeypatch.setattr(
        prepare_handler.boto3, "Session", lambda: SimpleNamespace(get_credentials=lambda: None)
    )
    monkeypatch.setattr(
        prepare_handler.sts, "assume_role", lambda *_a, **_k: {"AWS_ACCESS_KEY_ID": "target"}
    )
    monkeypatch.setattr(prepare_handler.s3, "presign_put", presign_put)
    monkeypatch.setattr(
        prepare_handler.s3, "presign_get", lambda bucket, key, expires_in: f"GET {bucket} {key} {expires_in}"
    )
    monkeypatch.setattr(prepare_handler.s3, "head_object", lambda *_a, **_k: None)
    monkeypatch.setattr(prepare_handler.s3, "upload_file", lambda *_a, **_k: None)
    monkeypatch.setattr(prepare_handler.sops, "encrypt_file", encrypt)
    monkeypatch.setattr(prepare_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(run_folder_secrets, "get_infracost_api_key", lambda path: f"key from {path}")
    monkeypatch.setattr(prepare_handler, "shallow_clone", lambda *_a, **_k: str(clone))
    monkeypatch.setattr(prepare_handler, "cleanup_clone", lambda _path: None)
    monkeypatch.setattr(prepare_handler, "build_package", lambda *_a, **_k: str(archive))
    monkeypatch.setattr(prepare_handler.engine, "invoke_init_job", lambda *_a: None)
    monkeypatch.setattr(prepare_handler.engine, "start_codebuild_execution", lambda *_a: None)
    monkeypatch.setattr(prepare_handler, "put_folder_submission", lambda **_k: None)
    monkeypatch.setattr(prepare_handler, "_notify_after_acceptance", lambda **_k: {})
    # The layout imports the reader by name. The source-run lookup imports it on each call.
    monkeypatch.setattr(run_artifact_layout, "get_run", get_run)
    monkeypatch.setattr(run_registry, "get_run", get_run)

    event = {
        "action": action,
        "run_id": RUN_ID,
        "folder": "infra/vpc",
        "budget": 900,
        "deadline_at": "2999-01-01T00:00:00Z",
        "attempt": 0,
        "upstream_urls": {
            "tofu": "https://tofu",
            "tfsec": "https://tfsec",
            "infracost": "https://infracost",
        },
        "folder_config": {"account_alias": "target", "tf_runtime": "tofu:1.10.6"},
        "git_url": "https://github.com/org/repo.git",
        "repo_name": "org/repo",
        "commit_hash": "A" * 40,
        "ssm_openci_tf_github_token": "/openci-tf/github/token",
        "ssm_infracost_api_key": "/openci-tf/infracost/key",
        "rules_commit": None,
        "rules_tree": None,
        **frozen_account_fields(poweruser_role_name="target-poweruser"),
    }
    if action in PLAN_ARTIFACT:
        event["folder_pin"] = {
            "account_id": "123456789012",
            "tf_runtime": "tofu:1.10.6",
            "source_run_id": SOURCE_RUN_ID,
            "plan_sha256": "b" * 64,
            "plan_artifact_name": PLAN_ARTIFACT[action],
        }
    prepare_handler.handler(event, None)
    assert len(captured) == 1
    return captured[0], runs_read


@pytest.mark.parametrize(
    "action", ["plan", "drift", "report", "plan_destroy", "apply", "destroy"]
)
def test_full_secrets_dict_per_action(monkeypatch, tmp_path, action):
    secrets, _runs_read = _prepare(monkeypatch, tmp_path, action)

    assert secrets == EXPECTED_SECRETS[action]


@pytest.mark.parametrize(
    ("action", "own_reads", "source_reads"),
    [
        ("plan", 2, 0),
        ("drift", 1, 0),
        ("report", 2, 0),
        ("plan_destroy", 2, 0),
        ("apply", 1, 1),
        ("destroy", 1, 1),
    ],
)
def test_get_run_count_per_action(monkeypatch, tmp_path, action, own_reads, source_reads):
    _secrets, runs_read = _prepare(monkeypatch, tmp_path, action)

    assert runs_read.count(RUN_ID) == own_reads
    assert runs_read.count(SOURCE_RUN_ID) == source_reads
    assert len(runs_read) == own_reads + source_reads
