# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The terraform.tfvars files that the foundation and deploy recipes write."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Each stored setting is one file named after its key. An unset key gets the real
# ParameterNotFound text, because ssm_config.sh uses a default only for that error.
_AWS_STUB = """#!/usr/bin/env bash
set -euo pipefail
echo "aws $*" >>"$CALLS"
if [ "$1" = ssm ] && [ -n "$SSM_ERROR" ]; then
  echo "$SSM_ERROR" >&2
  exit 254
fi
case "$1 $2" in
"sts get-caller-identity") echo 123456789012 ;;
"ssm get-parameter")
  [ "$3" = --name ] || exit 2
  key="${4#/openci-tf/install/openci-demo/}"
  if [ -f "$SETTINGS_DIR/$key" ]; then
    cat "$SETTINGS_DIR/$key"
  else
    echo "An error occurred (ParameterNotFound) when calling the GetParameter operation: " >&2
    exit 254
  fi
  ;;
"ssm get-parameters-by-path")
  for flag in "--path /openci-tf/install/openci-demo" --with-decryption "--output json"; do
    [[ " $* " = *" $flag "* ]] || { echo "by-path read without $flag" >&2; exit 2; }
  done
  # The AWS CLI joins the pages of ten itself, unless a flag stops it after the first.
  count=1000
  if [[ " $* " = *" --no-paginate "* || " $* " = *" --max-items "* ]]; then count=10; fi
  for file in "$SETTINGS_DIR"/*; do
    [ -f "$file" ] || continue
    jq -Rs --arg name "/openci-tf/install/openci-demo/${file##*/}" \
      '{Name: $name, Type: "SecureString", Value: rtrimstr("\\n")}' "$file"
  done | jq -s --argjson count "$count" '{Parameters: .[:$count]}'
  ;;
"ecr get-login-password") echo password ;;
"s3api get-object")
  echo "An error occurred (NoSuchKey) when calling the GetObject operation: " >&2
  exit 254
  ;;
*)
  echo "unexpected aws call: $*" >&2
  exit 2
  ;;
esac
"""
_TERRAFORM_STUB = '#!/usr/bin/env bash\necho "terraform $*" >>"$CALLS"\n'
# docker login reads the password from a pipe; an unread pipe can fail the recipe (141).
_DOCKER_STUB = '#!/usr/bin/env bash\nif [ "$1" = login ]; then cat >/dev/null; fi\n'
_NO_OP_STUB = "#!/usr/bin/env bash\nexit 0\n"

_TARGETS_ONLY = {"target_account_ids": '["123456789012"]'}
_ALL_SET = {
    "target_account_ids": '["123456789012", "210987654321"]',
    "run_history_retention_days": "45",
    "run_folder_max_concurrency": "7",
    "tmp_lifecycle_days": "4",
    "package_lifecycle_days": "31",
    "done_lifecycle_days": "366",
    "plan_retention_days": "2",
    "api_caller_policy_json": '{"role/console": {"actions": ["plan", "report"]}}',
    "enable_apply": "true",
    "aws_console_start_url": "https://example.awsapps.com/start#/",
    "aws_console_role_name": 'Read "Only"',
}

_FOUNDATION_DEFAULTS = """\
aws_region = "eu-west-1"
name_prefix = "openci-demo"
tmp_lifecycle_days = "3"
package_lifecycle_days = "30"
done_expiration_days = "365"
plan_retention_days = "1"
"""
_FOUNDATION_ALL_SET = """\
aws_region = "eu-west-1"
name_prefix = "openci-demo"
tmp_lifecycle_days = "4"
package_lifecycle_days = "31"
done_expiration_days = "366"
plan_retention_days = "2"
"""
_DEPLOY_DEFAULTS = """\
aws_region = "eu-west-1"
image_tag = "9.9"
target_account_ids = ["123456789012"]
run_history_retention_days = "90"
run_folder_max_concurrency = "40"
tmp_lifecycle_days = "3"
package_lifecycle_days = "30"
done_lifecycle_days = "365"
plan_retention_days = "1"
api_caller_policy_json = {}
enable_apply = "false"
aws_console_start_url = ""
aws_console_role_name = ""
"""
_DEPLOY_ALL_SET = """\
aws_region = "eu-west-1"
image_tag = "9.9"
target_account_ids = ["123456789012", "210987654321"]
run_history_retention_days = "45"
run_folder_max_concurrency = "7"
tmp_lifecycle_days = "4"
package_lifecycle_days = "31"
done_lifecycle_days = "366"
plan_retention_days = "2"
api_caller_policy_json = {"role/console": {"actions": ["plan", "report"]}}
enable_apply = "true"
aws_console_start_url = "https://example.awsapps.com/start#/"
aws_console_role_name = "Read \\"Only\\""
"""


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _run_recipe(
    tmp_path: Path, recipe: str, settings: dict[str, str], ssm_error: str = ""
) -> tuple[subprocess.CompletedProcess[str], Path, list[str]]:
    """Run one recipe of the real justfile.

    Return the finished process, its work directory and its aws and terraform calls
    in order. With ssm_error every SSM call fails with that text.
    """
    work = tmp_path / "work"
    shutil.copytree(_REPO_ROOT / "scripts", work / "scripts")
    shutil.copy(_REPO_ROOT / "justfile", work / "justfile")
    (work / "IMAGE_VERSION").write_text("9.9\n", encoding="utf-8")
    for root in ("foundation", "deploy"):
        (work / "infra" / root).mkdir(parents=True)
    # The kit modules the justfile imports are gitignored; just needs the files to exist.
    for line in (work / "justfile").read_text(encoding="utf-8").splitlines():
        if line.startswith("import '"):
            module = work / line.split("'")[1]
            module.parent.mkdir(parents=True, exist_ok=True)
            module.write_text("", encoding="utf-8")
    # The source upload needs a Git worktree and has its own tests.
    _write_executable(work / "scripts/upload_source.sh", _NO_OP_STUB)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_executable(stubs / "aws", _AWS_STUB)
    _write_executable(stubs / "terraform", _TERRAFORM_STUB)
    _write_executable(stubs / "docker", _DOCKER_STUB)
    calls = tmp_path / "calls"
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    for key, value in settings.items():
        (settings_dir / key).write_text(f"{value}\n", encoding="utf-8")

    completed = subprocess.run(
        ["just", "--justfile", str(work / "justfile"), "--working-directory", str(work), recipe],
        env=os.environ
        | {
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls),
            "SETTINGS_DIR": str(settings_dir),
            "SSM_ERROR": ssm_error,
            "OPENCI_TF_PROJECT": "openci-demo",
            "AWS_REGION": "eu-west-1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, work, calls.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("recipe", "settings", "root", "expected"),
    [
        pytest.param("foundation", {}, "foundation", _FOUNDATION_DEFAULTS, id="foundation-defaults"),
        pytest.param("foundation", _ALL_SET, "foundation", _FOUNDATION_ALL_SET, id="foundation-all-set"),
        pytest.param(
            "foundation-destroy", {}, "foundation", _FOUNDATION_DEFAULTS, id="foundation-destroy-defaults"
        ),
        pytest.param(
            "foundation-destroy", _ALL_SET, "foundation", _FOUNDATION_ALL_SET, id="foundation-destroy-all-set"
        ),
        # deploy refuses to run without target accounts; deploy-destroy uses [].
        pytest.param("deploy", _TARGETS_ONLY, "deploy", _DEPLOY_DEFAULTS, id="deploy-defaults"),
        pytest.param("deploy", _ALL_SET, "deploy", _DEPLOY_ALL_SET, id="deploy-all-set"),
        pytest.param(
            "deploy-destroy",
            {},
            "deploy",
            _DEPLOY_DEFAULTS.replace('["123456789012"]', "[]"),
            id="deploy-destroy-defaults",
        ),
        pytest.param("deploy-destroy", _ALL_SET, "deploy", _DEPLOY_ALL_SET, id="deploy-destroy-all-set"),
    ],
)
def test_deploy_and_foundation_tfvars_bytes(
    tmp_path: Path, recipe: str, settings: dict[str, str], root: str, expected: str
) -> None:
    completed, work, _ = _run_recipe(tmp_path, recipe, settings)

    assert completed.returncode == 0, completed.stderr
    assert (work / "infra" / root / "terraform.tfvars").read_bytes() == expected.encode()


def test_get_all_reads_more_than_ten_keys(tmp_path: Path) -> None:
    """A by-path page holds ten keys; a key on a later page is set, not unset."""
    policy = '{\n  "role/console": {"actions": ["plan"]}\n}'
    settings = _ALL_SET | {
        "api_caller_policy_json": policy,
        "console_token": "not-a-tfvar",
        "engine_name": "not-a-tfvar",
        "gitops_repo": "example/not-a-tfvar",
    }

    completed, work, _ = _run_recipe(tmp_path, "deploy", settings)

    assert completed.returncode == 0, completed.stderr
    expected = _DEPLOY_ALL_SET.replace(_ALL_SET["api_caller_policy_json"], policy)
    assert (work / "infra/deploy/terraform.tfvars").read_bytes() == expected.encode()


@pytest.mark.parametrize("recipe", ["foundation", "foundation-destroy", "deploy", "deploy-destroy"])
def test_failed_bulk_read_stops(tmp_path: Path, recipe: str) -> None:
    """Only an unset key gives a default: a denied read writes no file and runs no terraform."""
    denied = "An error occurred (AccessDeniedException) when calling the operation: denied"

    completed, work, calls = _run_recipe(tmp_path, recipe, _ALL_SET, ssm_error=denied)

    assert completed.returncode != 0
    assert denied in completed.stderr
    assert not list(work.glob("infra/*/terraform.tfvars"))
    assert not [call for call in calls if call.startswith("terraform ")]


def test_missing_key_keeps_its_error(tmp_path: Path) -> None:
    """deploy stops with its own message when only target_account_ids is unset."""
    settings = {key: value for key, value in _ALL_SET.items() if key != "target_account_ids"}

    completed, work, calls = _run_recipe(tmp_path, "deploy", settings)

    assert completed.returncode == 1
    assert (
        "ERROR: set target accounts first: "
        "just config set target_account_ids '[\"123456789012\"]'\n"
    ) in completed.stderr
    assert not (work / "infra/deploy/terraform.tfvars").exists()
    assert not [call for call in calls if call.startswith("terraform ")]


@pytest.mark.parametrize("recipe", ["foundation", "foundation-destroy", "deploy", "deploy-destroy"])
def test_each_recipe_reads_ssm_once(tmp_path: Path, recipe: str) -> None:
    completed, _, calls = _run_recipe(tmp_path, recipe, _ALL_SET)

    assert completed.returncode == 0, completed.stderr
    assert len([call for call in calls if call.startswith("aws ssm ")]) == 1
