# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A folder committed with a decomposed Unicode name runs from its real package."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.domain.cmd_builder import script_generator
from src.domain.engine.execution_id import compose_execution_id
from src.services.run_folder import prepare_and_submit
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.fake_github import FakeGitHub
from tests.helpers.frozen_account import apply_prepare_handler_env, frozen_account_fields
from tests.helpers.pull_request_flow import PullRequestFlow

_COMMITTED = "infra/cafe\u0301"
_CANONICAL = "infra/caf\u00e9"
_PAT = "github_pat_testtoken"


class _Submission:
    """Prepare one folder with the real script, package and secrets. AWS and Git are fakes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clone: Path, work: Path) -> None:
        self.archive = work / "uploaded.zip"
        self.secrets: dict[str, str] = {}
        self.payload: dict[str, Any] = {}
        self.cleaned: list[str] = []
        self.session_policy = ""
        apply_prepare_handler_env(monkeypatch)
        for name in ("PACKAGE", "DONE", "TMP"):
            monkeypatch.setenv(f"{name}_BUCKET_NAME", name.lower())
        monkeypatch.setenv("KMS_KEY_ARN", "kms")
        monkeypatch.setenv("ENGINE_INIT_LAMBDA_NAME", "engine")
        monkeypatch.setenv("ENGINE_CODEBUILD_STATE_MACHINE_ARN", "arn:engine")
        monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)

        def encrypt(plain: str, _key: str) -> str:
            self.secrets = json.loads(Path(plain).read_text())
            encrypted = work / "encrypted.json"
            encrypted.write_text("ciphertext")
            return str(encrypted)

        def assume(*_: Any, policy_json: str, **__: Any) -> dict[str, str]:
            self.session_policy = policy_json
            return {"AWS_ACCESS_KEY_ID": "target"}

        def submit(_target: str, body: dict[str, Any]) -> dict[str, Any]:
            self.payload = body
            return {}

        module = prepare_and_submit
        monkeypatch.setattr(module.boto3, "Session", lambda: SimpleNamespace(get_credentials=lambda: None))
        monkeypatch.setattr(module.sts, "assume_role", assume)
        monkeypatch.setattr(module.sops, "encrypt_file", encrypt)
        monkeypatch.setattr(module, "shallow_clone", lambda *_, **__: str(clone))
        monkeypatch.setattr(module, "cleanup_clone", self.cleaned.append)
        monkeypatch.setattr(module, "get_github_token", lambda _: "token")
        monkeypatch.setattr(module, "_notify_after_acceptance", lambda **_: {})
        monkeypatch.setattr(module.s3, "presign_get", lambda _bucket, key, *_, **__: f"get:{key}")
        monkeypatch.setattr(module.s3, "presign_put", lambda _bucket, key, *_, **__: f"put:{key}")
        monkeypatch.setattr(module.s3, "head_object", lambda *_, **__: None)
        monkeypatch.setattr(module.s3, "upload_file", lambda path, *_, **__: shutil.copy(path, self.archive))
        monkeypatch.setattr(module.engine, "invoke_init_job", submit)
        monkeypatch.setattr(module.engine, "start_codebuild_execution", submit)


def _planned_item(monkeypatch: pytest.MonkeyPatch, clone: Path) -> dict[str, Any]:
    """The Map item of the automatic plan that a push to the folder starts."""
    read_arn = "arn:aws:states:us-east-1:123456789012:stateMachine:openci-tf-plan"
    for name in (
        "STEP_FUNCTION_ARN",
        "PLAN_STEP_FUNCTION_ARN",
        "PLAN_DESTROY_STEP_FUNCTION_ARN",
        "DRIFT_STEP_FUNCTION_ARN",
        "REPORT_STEP_FUNCTION_ARN",
    ):
        monkeypatch.setenv(name, read_arn)
    github = FakeGitHub(monkeypatch, pat=_PAT)
    github.changed_files = [{"filename": f"{_COMMITTED}/main.tf", "status": "modified"}]
    flow = PullRequestFlow(monkeypatch, clone, github, _PAT, ["infra", _COMMITTED])
    flow.settings_row["auto_plan"] = True
    (clone / _COMMITTED / "main.tf").write_text("terraform {}\n")
    flow.pull_request("synchronize")
    assert flow.run_execution(render_read_outer_definition()) == "Done"
    [[item]] = flow.read_run.maps
    return item


def _apply_event(item: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("LANE_MODE", "apply")
    pin = {
        "account_id": item["account_id"],
        "tf_runtime": "tofu:1.10.6",
        "source_run_id": item["run_id"],
        "plan_sha256": "b" * 64,
        "plan_artifact_name": "plan.tfplan",
    }
    return {**item, "action": "apply", "folder_pin": pin, **frozen_account_fields(poweruser_role_name="power")}


def _run_package(archive: Path, work: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Extract the package as the engine worker does and run its script with a fake tofu."""
    root = work / "engine"
    with zipfile.ZipFile(archive) as contents:
        for member in contents.infolist():
            contents.extract(member, root)
    tools = work / "tools"
    tools.mkdir()
    calls = work / "calls"
    tofu = tools / "tofu"
    tofu.write_text('#!/bin/bash\n[ -f main.tf ] || exit 8\necho "$1 $PWD" >> "$CALLS"\n[ "$1" != validate ] || exit 7\n')
    tofu.chmod(0o755)
    completed = subprocess.run(
        ["bash", "openci_tf_run.sh"],
        cwd=root,
        env={**os.environ, "ARTIFACTS_DIR": str(work / "artifacts"), "CALLS": str(calls)},
        text=True,
        capture_output=True,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return completed, [line.replace(str(root.resolve()), "<package>") for line in lines]


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_the_packaged_script_enters_the_committed_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str
) -> None:
    clone, work = tmp_path / "clone", tmp_path / "work"
    clone.mkdir()
    work.mkdir()
    item = _planned_item(monkeypatch, clone)
    assert item["folder"] == _CANONICAL
    event = {**item, **frozen_account_fields()} if action == "plan" else _apply_event(item, monkeypatch)
    submission = _Submission(monkeypatch, clone, work)
    monkeypatch.setattr(script_generator, "_installer_specs", lambda _: [])
    monkeypatch.setattr(script_generator, "bin_dir", lambda _: str(work / "tools"))

    result = prepare_and_submit.handler(event, None)

    completed, calls = _run_package(submission.archive, work)
    # The fake tofu stops the script at validate, which is after the directory change.
    assert completed.returncode == 7, completed.stderr
    assert calls == [f"init <package>/{_COMMITTED}", f"validate <package>/{_COMMITTED}"]
    assert submission.cleaned == [str(clone)]
    # Everything that names the folder outside the package keeps the canonical key.
    assert result["exec_id"] == compose_execution_id(item["run_id"], _CANONICAL, 0) == item["execution_id"]
    outside = json.dumps([submission.secrets, submission.payload, submission.session_policy, result], ensure_ascii=False)
    assert _CANONICAL in outside
    assert _COMMITTED not in outside
    if action == "plan":
        assert submission.secrets["OPENCI_TF_FOLDER"] == _CANONICAL
