# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.errors import ConfigResolutionError
from src.core.models import FolderConfig
from src.domain.cmd_builder import script_generator
from src.domain.cmd_builder.cmd_resolver import resolve_commands
from src.domain.engine import checks
from src.domain.cmd_builder.installers import runtime_release
from src.domain.cmd_builder.script_generator import S3_CURL_HELPER, ScriptParams, render
from src.domain.config.outer_state import resolve_outer_state
from src.domain.formatters.artifacts import plan_check_section
from src.platform.aws.sops import encrypt_file


def _upload_content_type_case_lines(script: str) -> list[str]:
    lines = script.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == 'case "$name" in')
    end = next(i for i in range(start, len(lines)) if lines[i].strip() == "esac")
    return [line.strip() for line in lines[start : end + 1]]


def _simulate_upload_content_type(case_lines: list[str], artifact_name: str) -> str:
    for line in case_lines:
        if line.startswith("*.out)"):
            if artifact_name.endswith(".out") and not artifact_name.endswith(".output"):
                return "text/plain"
        elif line.startswith("*.output)"):
            if artifact_name.endswith(".output"):
                return "text/plain"
        elif line.startswith("*.json)"):
            if artifact_name.endswith(".json"):
                return "application/json"
        elif line.startswith("*)"):
            return "application/octet-stream"
    raise AssertionError(f"no upload content-type case matched {artifact_name!r}")


@pytest.mark.parametrize("verb", ["plan", "report"])
def test_native_output_artifacts_upload_with_text_plain_content_type(verb):
    """Regression: presigned tfsec.output/infracost.output require text/plain."""
    script = render(ScriptParams(verb=verb, execution_target="lambda"))
    case_lines = _upload_content_type_case_lines(script)
    assert any(line.startswith("*.output)") and "text/plain" in line for line in case_lines)
    for artifact in ("tfsec.output", "infracost.output"):
        assert _simulate_upload_content_type(case_lines, artifact) == "text/plain", artifact
    assert _simulate_upload_content_type(case_lines, "tfsec.json") == "application/json"
    assert _simulate_upload_content_type(case_lines, "tf/plan.out") == "text/plain"


@pytest.mark.parametrize("verb", ["apply", "destroy"])
def test_mutation_upload_helpers_map_output_suffix_to_text_plain(verb):
    script = render(ScriptParams(verb=verb, execution_target="lambda"))
    case_lines = _upload_content_type_case_lines(script)
    assert any(line.startswith("*.output)") and "text/plain" in line for line in case_lines)


@pytest.mark.parametrize("verb", ["plan", "drift", "report"])
def test_script_is_generated_for_each_safe_verb(verb):
    script = render(ScriptParams(verb=verb, execution_target="lambda", folder="folder with spaces"))
    assert "set -euo pipefail" in script
    assert "trap _on_exit EXIT" in script
    assert "upload_artifacts" in script
    assert 's3_curl - -H "Content-Type: $ctype" --upload-file "$artifact" "$url"' in script
    assert "cd 'folder with spaces'" in script


@pytest.mark.parametrize("verb", ["plan", "drift", "report", "plan_destroy", "apply", "destroy"])
def test_every_s3_transfer_in_the_script_goes_through_the_retrying_helper(verb):
    """Plain curl only fetches from a release host: the archive and the runtime's SHA256SUMS file."""
    script = render(ScriptParams(verb=verb, execution_target="lambda"))
    assert script.count("s3_curl() {") == 1
    body = script.replace(S3_CURL_HELPER, "")
    curl_lines = [line.strip() for line in body.splitlines() if "curl " in line and "s3_curl " not in line]
    archive = 'curl --fail-with-body --show-error --location "$upstream_url" -o "$archive"'
    sums = f'curl --fail-with-body --show-error --location {runtime_release("tofu", "1.10.6").sums_url!r} -o "$sums"'
    assert set(curl_lines) == {archive, sums}


def test_drift_exit_two_is_normalized_and_adversarial_flags_are_quoted_through_resolver():
    resolved = resolve_commands("drift", FolderConfig(account_alias="target", execution_target="codebuild", extra_flags=("-var=x; rm -rf /", "$(bad)")))
    script = render(ScriptParams(verb=resolved.verb, execution_target=resolved.execution_target, normalize_drift=resolved.normalize_drift, extra_flags=resolved.extra_flags))
    assert 'if [ true = true ]; then' in script
    assert '[ "$status" -eq 2 ]' in script
    assert '[ "$status" -eq 0 ]' in script
    assert "export PATH=/usr/local/bin:$PATH" in script
    assert "'$(bad)'" in script
    assert "'-var=x; rm -rf /'" in script


@pytest.mark.parametrize(
    "verb", ["plan", "plan_destroy", "drift", "report", "apply", "destroy"]
)
def test_every_runner_init_passes_s3_native_lockfile_flag(verb):
    """Decision 27: platform-driven runs always lock via the S3 lock file."""
    script = render(ScriptParams(verb=verb, execution_target="lambda"))
    assert "init -no-color -backend-config=use_lockfile=true" in script
    assert "dynamodb" not in script.lower()


def test_drift_script_is_runtime_only_without_tfsec_or_infracost():
    script = render(ScriptParams(verb="drift", execution_target="lambda"))
    assert "tofu init -no-color" in script
    assert "tofu validate -no-color" in script
    assert "tofu plan -no-color -detailed-exitcode" in script
    assert "tfsec" not in script.lower()
    assert "infracost" not in script.lower()


@pytest.mark.parametrize("verb", ["plan", "report"])
def test_plan_and_report_scripts_still_install_and_execute_shared_tools(verb):
    script = render(ScriptParams(verb=verb, execution_target="lambda"))
    assert "UPSTREAM_URL_TFSEC_1_28_10" in script
    assert "UPSTREAM_URL_INFRACOST_0_10_39" in script
    assert 'curl --fail-with-body --show-error --location "$upstream_url" -o "$archive"' in script
    assert 's3_curl - -H \'Content-Type: application/octet-stream\' --upload-file "$archive" "$cache_put_url"' in script
    put_lines = [line for line in script.splitlines() if '--upload-file "$archive"' in line and "cache_put_url" in line]
    assert put_lines
    assert all("--location" not in line for line in put_lines)
    assert "tfsec . --format json --soft-fail --out" in script
    assert "infracost breakdown --path . --format json --out-file" in script


@pytest.mark.parametrize(("tool", "action", "status"), [
    ("terraform", "plan", "pass"), ("tofu", "report", "warn"),
    ("terraform", "plan_destroy", "deny"), ("tofu", "plan", "syntax_error"),
    ("terraform", "plan", "eval_error"), ("tofu", "plan", "private_error"),
    ("terraform", "plan", "upload_failure"),
])
def test_saved_plan_checks_use_private_show_and_upload_before_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, action: str, status: str,
) -> None:
    root = tmp_path / "openci_tf_checks"
    root.mkdir()
    folder = tmp_path / "app"
    folder.mkdir()
    sentinel = "PRIVATE_PLAN_SENTINEL"
    (folder / "main.tf").write_text(f'output "private" {{\n  sensitive = true\n  value = "{sentinel}"\n}}\n')
    (folder / "checks.json").write_text('{"checks":[{"status":"pass"}]}')
    (folder / "opa").write_text("exit 0")
    (folder / "opa").chmod(0o755)
    rule = 'checks := [] if input.format_version'
    if status in {"warn", "deny"}:
        rule = f'checks := [{{"name":"guard","status":"{status}","message":"Check tags."}}] if input.format_version'
    errors = {
        "syntax_error": (f"checks if {{\n  input.foo ==\n}} # {sentinel}", "4: unexpected closing brace"),
        "eval_error": ("checks := [1 / 0] if input.format_version", "2: div: divide by zero"),
        "private_error": (
            "checks := [to_number(input.planned_values.outputs.private.value)]",
            "2: to_number: strconv.ParseFloat: parsing [redacted]: invalid syntax",
        ),
    }
    if status in errors:
        rule, detail = errors[status]
    (root / "0.rego").write_text("package helper\nok := true\n")
    (root / "1.rego").write_text(f"package openci\n{rule}\n")
    (root / "checks.py").write_bytes(Path(checks.__file__).read_bytes())
    digests = tuple((p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.iterdir())
    # The image installs the verified binaries. Replace only the network boundaries.
    monkeypatch.setattr(script_generator, "render_installer", lambda *_: "")
    script = render(ScriptParams(
        action, "codebuild", binary=tool, folder="app", pipeline_plan_focus=True,
        check_digests=digests, rules_pin=("b" * 40, "c" * 40), execution_budget=900,
        rule_paths=("helper.rego", "nested/guard.rego"),
    ))
    script = script.replace(S3_CURL_HELPER, 's3_curl() { cp "$5" "$6"; }')
    prefix = "DESTROY_PLAN" if action == "plan_destroy" else "PLAN"
    env = dict(os.environ, ARTIFACTS_DIR=str(tmp_path / "artifacts"), OPENCI_TF_PLAN_EXPIRES_AFTER_DAYS="7",
               OPENCI_TF_REPO_NAME="org/repo", OPENCI_TF_RUN_ID="run", OPENCI_TF_PINNED_SHA="a" * 40,
               OPENCI_TF_ACCOUNT_ID="998038917735", OPENCI_TF_FOLDER="app", OPENCI_TF_ACTION=action,
               OPENCI_TF_TF_RUNTIME=f"{tool}:1.12.2")
    for suffix in ("BINARY", "METADATA", "SHA256"):
        env[f"{prefix}_{suffix}_PUT_URL"] = str(tmp_path / suffix)
        env[f"OPENCI_TF_{prefix}{'_' + suffix if suffix != 'BINARY' else ''}_S3_URI"] = f"s3://tmp/{suffix}"
    if status != "upload_failure":
        env["ARTIFACT_PUT_URL_CHECKS_JSON"] = str(tmp_path / "uploaded")
    result = subprocess.run(["bash", "-c", script], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert (result.returncode == 0) == (status in {"pass", "warn"}), result.stderr
    assert sentinel not in result.stdout + result.stderr
    if status == "upload_failure":
        assert "missing plan check upload" in result.stderr
        return
    evidence = (tmp_path / "uploaded").read_text()
    assert sentinel not in evidence
    envelope = json.loads(evidence)
    assert envelope["plan_sha256"] == hashlib.sha256((tmp_path / "BINARY").read_bytes()).hexdigest()
    if status in errors:
        status = "error"
        message = envelope["checks"][0]["message"]
        assert message == f".openci_tf/rules/nested/guard.rego:{detail}"
        assert message in result.stderr
        assert message in (tmp_path / "artifacts/tf/plan.out").read_text()
        assert message in plan_check_section([{"folder": "app", "checks": envelope["checks"]}])
    assert envelope["action"] == action and envelope["checks"][0]["status"] == status
    assert not list((tmp_path / "artifacts").glob("*show*"))


def _write_folder_config(root: Path, runtime: str) -> None:
    config_dir = root / "infra/app/.openci_tf"
    config_dir.mkdir(parents=True)
    config_dir.joinpath("config.yaml").write_text(
        f"version: 1\ntf_runtime: {runtime}\naccount_alias: target\n"
    )


@pytest.mark.parametrize(
    ("runtime", "key"),
    [("tofu:1.10.6", "tofu:1.10.6"), ("terraform:1.10.5", "terraform:1.10.5")],
)
def test_drift_outer_state_requires_only_configured_runtime_url(tmp_path, runtime, key):
    _write_folder_config(tmp_path, runtime)
    result = resolve_outer_state(
        str(tmp_path),
        ["infra/app"],
        {key: f"https://downloads.example/{key}"},
        "drift",
    )
    assert result["upstream_urls"] == {key: f"https://downloads.example/{key}"}


def test_outer_state_allows_legacy_single_runtime_url_key(tmp_path):
    _write_folder_config(tmp_path, "tofu:1.10.6")
    result = resolve_outer_state(str(tmp_path), ["infra/app"], {"tofu": "https://downloads.example/tofu"}, "drift")
    assert result["upstream_urls"] == {"tofu:1.10.6": "https://downloads.example/tofu"}


# What the config0 add-on registers for a tenant repository: openci-tf's
# pinned list as it stood before any runtime version could run.
_OLD_PINNED_REGISTRATION = {
    "terraform:1.10.5": "https://releases.hashicorp.com/terraform/1.10.5/terraform_1.10.5_linux_amd64.zip",
    "terraform:1.12.2": "https://releases.hashicorp.com/terraform/1.12.2/terraform_1.12.2_linux_amd64.zip",
    "tofu:1.10.6": "https://github.com/opentofu/opentofu/releases/download/v1.10.6/tofu_1.10.6_linux_amd64.tar.gz",
    "tofu:1.12.6": "https://github.com/opentofu/opentofu/releases/download/v1.12.6/tofu_1.12.6_linux_amd64.tar.gz",
    "tfsec:1.28.10": "https://github.com/aquasecurity/tfsec/releases/download/v1.28.10/tfsec_1.28.10_linux_amd64.tar.gz",
    "infracost:0.10.39": "https://github.com/infracost/infracost/releases/download/v0.10.39/infracost-linux-amd64.tar.gz",
}


@pytest.mark.parametrize(
    ("runtime", "release_url"),
    [
        ("tofu:1.11.14", "https://github.com/opentofu/opentofu/releases/download/v1.11.14/tofu_1.11.14_linux_amd64.tar.gz"),
        ("terraform:1.11.4", "https://releases.hashicorp.com/terraform/1.11.4/terraform_1.11.4_linux_amd64.zip"),
    ],
)
def test_runtime_outside_the_old_pinned_list_resolves_to_its_release(tmp_path, runtime, release_url):
    _write_folder_config(tmp_path, runtime)

    result = resolve_outer_state(str(tmp_path), ["infra/app"], _OLD_PINNED_REGISTRATION, "plan")

    assert result["folder_configs"]["infra/app"]["tf_runtime"] == runtime
    assert result["upstream_urls"][runtime] == release_url


def test_outer_state_rejects_a_runtime_without_the_s3_lock_file_clearly(tmp_path):
    _write_folder_config(tmp_path, "terraform:1.9.8")
    with pytest.raises(ConfigResolutionError, match="terraform:1.9.8 predates S3 native state locking"):
        resolve_outer_state(
            str(tmp_path),
            ["infra/app"],
            {"terraform:1.9.8": "https://downloads.example/terraform"},
            "drift",
        )


def test_outer_state_resolves_mixed_terraform_and_tofu_versions(tmp_path):
    folders = []
    for folder, runtime in {
        "infra/tf185": "terraform:1.10.5",
        "infra/tf198": "terraform:1.12.2",
        "infra/tofu180": "tofu:1.10.6",
        "infra/tofu190": "tofu:1.12.6",
    }.items():
        config_dir = tmp_path / folder / ".openci_tf"
        config_dir.mkdir(parents=True)
        config_dir.joinpath("config.yaml").write_text(
            f"version: 1\ntf_runtime: {runtime}\naccount_alias: target\n"
        )
        folders.append(folder)

    upstream_urls = {runtime: f"https://downloads.example/{runtime}" for runtime in (
        "terraform:1.10.5",
        "terraform:1.12.2",
        "tofu:1.10.6",
        "tofu:1.12.6",
    )}
    result = resolve_outer_state(str(tmp_path), folders, upstream_urls, "drift")

    assert result["upstream_urls"] == upstream_urls


@pytest.mark.parametrize("action", ["plan", "report"])
def test_plan_and_report_outer_state_still_require_shared_installer_urls(tmp_path, action):
    _write_folder_config(tmp_path, "tofu:1.10.6")
    with pytest.raises(ConfigResolutionError, match="infracost:0.10.39"):
        resolve_outer_state(str(tmp_path), ["infra/app"], {"tofu:1.10.6": "https://downloads.example/tofu"}, action)

    result = resolve_outer_state(
        str(tmp_path),
        ["infra/app"],
        {
            "tofu:1.10.6": "https://downloads.example/tofu",
            "tfsec:1.28.10": "https://downloads.example/tfsec",
            "infracost:0.10.39": "https://downloads.example/infracost",
        },
        action,
    )
    assert set(result["upstream_urls"]) == {"tofu:1.10.6", "tfsec:1.28.10", "infracost:0.10.39"}


def test_sops_uses_minimal_environment_and_wipes_plaintext(tmp_path, monkeypatch):
    plaintext = tmp_path / "secrets.json"
    plaintext.write_text("secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "lambda-identity")
    captured = {}

    def runner(command, **kwargs):
        captured.update(kwargs)
        Path(command[3]).write_text("encrypted")
        return SimpleNamespace(returncode=0, stderr="")

    encrypted = encrypt_file(str(plaintext), "arn:aws:kms:region:account:key/id", runner)
    assert Path(encrypted).read_text() == "encrypted"
    assert captured["env"]["AWS_ACCESS_KEY_ID"] == "lambda-identity"
    assert captured["env"]["SOPS_KMS_ARN"].endswith("key/id")
    assert not plaintext.exists()
def test_sops_wipes_plaintext_when_runner_fails(tmp_path):
    plaintext = tmp_path / "secrets.json"
    plaintext.write_text("secret")
    with pytest.raises(RuntimeError, match="sops encryption failed"):
        encrypt_file(str(plaintext), "key", lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stderr="no"))
    assert not plaintext.exists()
