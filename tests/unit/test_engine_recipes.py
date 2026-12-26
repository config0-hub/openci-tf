# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The engine recipes run the engine scripts on the ENGINE_REPO_PATH checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENGINE_SCRIPTS = ("engine_install.sh", "engine_uninstall.sh")


def _run_engine_recipe(tmp_path: Path, recipe: str) -> tuple[str, list[str]]:
    """Run one recipe of the real justfile with both engine scripts stubbed.

    Returns the engine path and what the stubs recorded: the script name, then
    each argument on its own line.
    """
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(_REPO_ROOT / "justfile", work / "justfile")
    shutil.copy(_REPO_ROOT / "scripts/phase_timing.sh", work / "scripts/phase_timing.sh")
    calls = tmp_path / "calls"
    for name in _ENGINE_SCRIPTS:
        stub = work / "scripts" / name
        stub.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" {name} "$@" >> "{calls}"\n', encoding="utf-8"
        )
        stub.chmod(0o755)
    engine = tmp_path / "engine checkout"
    engine.mkdir()

    completed = subprocess.run(
        ["just", "--justfile", str(work / "justfile"), "--working-directory", str(work), recipe],
        env=os.environ | {"ENGINE_REPO_PATH": str(engine)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return str(engine), calls.read_text(encoding="utf-8").splitlines()


def test_engine_recipe_calls_the_install_script(tmp_path):
    engine, calls = _run_engine_recipe(tmp_path, "engine")
    assert calls == ["engine_install.sh", engine]


def test_engine_destroy_recipe_calls_the_uninstall_script(tmp_path):
    engine, calls = _run_engine_recipe(tmp_path, "engine-destroy")
    assert calls == ["engine_uninstall.sh", engine]


@pytest.mark.parametrize("project,legacy", [
    ("openci-tf", ""), ("custom", "internal"), ("custom", "done"), ("x" * 34, ""),
    ("x" * 35, ""), ("openci-tf", "denied"),
])
def test_engine_install_bucket_prefix(tmp_path, project, legacy):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("engine_install.sh", "account_bucket_exists.sh", "engine_state_key.sh", "generate_backend.sh"):
        shutil.copy(_REPO_ROOT / "scripts" / name, scripts / name)
    engine = tmp_path / "engine"
    deploy = engine / "infra/02-deploy"
    deploy.mkdir(parents=True)
    (engine / "infra/01-ecr").mkdir()
    (engine / "scripts").mkdir()
    stubs = {
        scripts / "upload_source.sh": "",
        engine / "scripts/build-release-zip.sh": "",
        engine / "scripts/mirror-image.sh": "",
        engine / "scripts/generate_tfvars.sh": 'echo "$ADDITIONAL_RESULT_BUCKET_ARNS_JSON" > terraform.tfvars',
        tmp_path / "terraform": "",
        tmp_path / "tofu": "echo 123456789012.dkr.ecr.us-east-1.amazonaws.com/engine",
        tmp_path / "git": "echo abcdef0",
        tmp_path / "aws": """
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "s3api list-buckets")
    if [ "$LEGACY" = denied ]; then echo AccessDenied >&2; exit 254; fi
    if [[ -n "$LEGACY" && "$4" == *"'$OPENCI_TF_PROJECT-$LEGACY'"* ]]; then
      echo "$OPENCI_TF_PROJECT-$LEGACY"
    fi ;;
  "s3api head-object") echo NoSuchKey >&2; exit 254 ;;
  "kms describe-key") echo arn:aws:kms:us-east-1:123456789012:key/example ;;
  "s3 cp") ;;
  *) exit 99 ;;
esac
""",
    }
    for path, body in stubs.items():
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)
    result = subprocess.run(
        ["bash", scripts / "engine_install.sh", engine], cwd=tmp_path, text=True, capture_output=True,
        env=dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", OPENCI_TF_PROJECT=project, LEGACY=legacy),
    )
    tfvars = deploy / "terraform.tfvars"
    if legacy == "denied" or len(project) > 34:
        assert result.returncode != 0
        assert ("AccessDenied" if legacy == "denied" else "63 characters") in result.stderr
        assert not tfvars.exists()
        return
    assert result.returncode == 0, result.stderr
    assert f"arn:aws:s3:::{project}-done-123456789012" in tfvars.read_text()
    if legacy:
        assert "bucket_prefix" not in tfvars.read_text()
    else:
        assert f'bucket_prefix = "{project}-engine-123456789012"' in tfvars.read_text()
