# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Managed plan arguments and native CLI behavior with local, synthetic state."""

import fcntl
import json
import os
import subprocess

import pytest

from src.core.errors import ConfigResolutionError, ConfigValidationError, SsmEnvError
from src.domain.cmd_builder import script_generator
from src.domain.cmd_builder.script_generator import ScriptParams, render
from src.domain.config.folder_config import parse_folder_config
from src.domain.config.outer_state import resolve_outer_state
from src.domain.ssm_env.dotenv import parse_dotenv


@pytest.mark.parametrize("flag", [
    "-destroy", "--destroy=1", " -destroy ", "-destroy=false", "--refresh-only",
    "-refresh=false", "--refresh=0", "-detailed-exitcode=false", "--detailed-exitcode=0",
    "-lock=false", "--lock=F", "--out", "--out=other", "-state=other",
    "-h", "--help", "help", "-v", "--version", "-des\0troy",
])
def test_folder_rejects_overrides_of_managed_plan_arguments(flag):
    with pytest.raises(ConfigValidationError, match="extra_flags"):
        parse_folder_config(json.dumps({"account_alias": "target", "extra_flags": [flag]}))


@pytest.mark.parametrize("focused", [True, False])
@pytest.mark.parametrize(("action", "flags"), [
    ("plan", ("--destroy",)),
    ("report", ("-destroy=true",)),
    ("plan_destroy", ("-destroy=false", "-replace=terraform_data.one")),
    ("plan", ("--out", "other")),
    ("drift", ("-replace=terraform_data.one", "-detailed-exitcode=false")),
    ("drift", ("--lock=false",)),
])
def test_render_rechecks_flags_from_rehydrated_folder(action, flags, focused):
    with pytest.raises(ValueError, match="extra_flags"):
        render(ScriptParams(action, "lambda", extra_flags=flags, pipeline_plan_focus=focused))


@pytest.mark.parametrize("name", [
    "TF_CLI_ARGS", "TF_CLI_ARGS_plan", "TF_CLI_ARGS_apply", "TF_CLI_ARGS_init",
    "TF_CLI_ARGS_show",
])
def test_ssm_cannot_supply_implicit_cli_options(name):
    with pytest.raises(SsmEnvError, match="protected") as error:
        parse_dotenv(f'export {name}="-lock=false -var=private=value"')
    assert "private" not in str(error.value)


@pytest.mark.parametrize("pipeline", [None, "stack"])
def test_repository_cannot_select_destroy_mode(tmp_path, pipeline):
    config = tmp_path / "infra/.openci_tf/config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("account_alias: target\nextra_flags: ['-destroy']\n")
    definition = tmp_path / ".openci_tf/pipelines/stack.yaml"
    definition.parent.mkdir(parents=True)
    definition.write_text("steps:\n  - folder: infra\n")
    urls = {"tfsec": "https://example.invalid/tfsec", "infracost": "https://example.invalid/cost"}
    with pytest.raises(ConfigResolutionError, match="extra_flags"):
        resolve_outer_state(str(tmp_path), ["infra"], urls, "plan", pipeline=pipeline)


@pytest.mark.parametrize(("flags", "expected"), [
    (["-var", "mode=-destroy", "-var-file=two words.tfvars"],
     "-var mode=-destroy '-var-file=two words.tfvars'"),
    (["-parallelism=4", "-target=terraform_data.one", "-replace=terraform_data.one"],
     "-parallelism=4 -target=terraform_data.one -replace=terraform_data.one"),
    (["-lock=true", "-lock-timeout=5m", "-refresh=true"], "-lock=true -lock-timeout=5m -refresh=true"),
])
def test_native_customization_keeps_flag_values_literal(flags, expected):
    config = parse_folder_config(json.dumps({"account_alias": "target", "extra_flags": flags}))
    script = render(ScriptParams("plan", "lambda", extra_flags=config.extra_flags))
    assert expected in script
    assert parse_dotenv("TF_VAR_mode=-destroy") == {"TF_VAR_mode": "-destroy"}


@pytest.mark.parametrize("verb", ["apply", "destroy"])
def test_implicit_apply_flags_cannot_change_lock_or_pinned_input(verb, tmp_path):
    script = render(ScriptParams(verb, "codebuild"))
    setup, trap, _ = script.partition("trap _on_exit EXIT")
    assert trap
    result = subprocess.run(
        ["bash", "-c", setup + 'test -z "${TF_CLI_ARGS_apply:-}" && test -z "${TF_CLI_ARGS:-}"'],
        env={"TF_CLI_ARGS_apply": "-lock=false other.tfplan", "TF_CLI_ARGS": "-lock=false"},
        cwd=tmp_path,
    )
    assert result.returncode == 0
    assert 'apply -no-color "$PINNED_PLAN_FILE"' in script


@pytest.fixture(params=["terraform", "tofu"])
def local_runner(request, tmp_path, monkeypatch):
    """Use the built-in provider. Only installation and remote uploads are stubbed."""
    tool = request.param
    (tmp_path / "main.tf").write_text('resource "terraform_data" "one" {}\n')
    (tmp_path / "terraform.tfstate").write_text(json.dumps({
        "version": 4, "terraform_version": "1.10.0", "serial": 1,
        "lineage": "de95c2af-5555-4d7c-9809-92d71b1dcbbb", "outputs": {},
        "resources": [{
            "mode": "managed", "type": "terraform_data", "name": "one",
            "provider": 'provider["terraform.io/builtin/terraform"]',
            "instances": [{"schema_version": 0, "attributes": {
                "id": "one", "input": None, "output": None, "triggers_replace": None,
            }}],
        }],
    }))
    monkeypatch.setattr(script_generator, "_installer_specs", lambda _: [])
    monkeypatch.setattr(script_generator, "bin_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(script_generator, "_PLAN_ARTIFACT_HELPER", "upload_plan_binary_artifact() { :; }")
    monkeypatch.setattr(script_generator, "_DESTROY_PLAN_ARTIFACT_HELPER", "upload_destroy_plan_binary_artifact() { :; }")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CHECKPOINT_DISABLE": "1",
           "ARTIFACTS_DIR": str(tmp_path / "artifacts")}

    def run(action, flags=(), **ambient):
        script = render(ScriptParams(action, "lambda", binary=tool, extra_flags=flags,
                                     pipeline_plan_focus=action == "plan"))
        return subprocess.run(["bash", "-c", script], cwd=tmp_path, env={**env, **ambient},
                              capture_output=True, text=True)

    def actions(filename):
        output = subprocess.check_output(
            [tool, "show", "-json", f"artifacts/binary-plan/{filename}"], cwd=tmp_path, env=env,
        )
        return json.loads(output)["resource_changes"][0]["change"]["actions"]

    return run, actions


def test_saved_plan_mode_and_replacement(local_runner, tmp_path):
    run, actions = local_runner
    ordinary = run("plan", TF_CLI_ARGS_plan="-destroy")
    assert ordinary.returncode == 0, ordinary.stderr
    assert actions("plan.tfplan") == ["no-op"]
    replacement = run("plan", ("-replace=terraform_data.one",))
    assert replacement.returncode == 0, replacement.stderr
    assert actions("plan.tfplan") == ["delete", "create"]
    destroy = run("plan_destroy")
    assert destroy.returncode == 0, destroy.stderr
    assert actions("destroy.plan.tfplan") == ["delete"]
    # Removing the resource from configuration is still an ordinary change.
    (tmp_path / "main.tf").write_text("terraform {}\n")
    removal = run("plan")
    assert removal.returncode == 0, removal.stderr
    assert actions("plan.tfplan") == ["delete"]


def test_native_drift_exit_codes(local_runner, tmp_path):
    run, _ = local_runner
    evidence = tmp_path / "artifacts/drift.json"
    clean = run("drift", TF_CLI_ARGS="-lock=false", TF_CLI_ARGS_plan="-destroy")
    assert clean.returncode == 0, clean.stderr
    assert json.loads(evidence.read_text()) == {"drift": False}
    changed = run("drift", ("-replace=terraform_data.one",))
    assert changed.returncode == 0, changed.stderr
    assert json.loads(evidence.read_text()) == {"drift": True}
    failed = run("drift", ("-var-file=missing.tfvars",))
    assert failed.returncode == 1
    assert not evidence.exists()


def test_inherited_plan_arguments_cannot_disable_locking(local_runner, tmp_path):
    run, _ = local_runner
    with (tmp_path / "terraform.tfstate").open("r+") as state:
        fcntl.lockf(state, fcntl.LOCK_EX)
        result = run("drift", TF_CLI_ARGS_plan="-lock=false")
    assert result.returncode == 1
    assert "Error acquiring the state lock" in result.stdout
    assert not (tmp_path / "artifacts/drift.json").exists()
