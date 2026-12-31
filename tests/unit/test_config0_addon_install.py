# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contracts for the config0-addon install path (installers, justfile, infra, release)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG0_ADDON = _REPO_ROOT / "install" / "config0_addon.py"
_REGISTER_REPO = _REPO_ROOT / "install" / "register_repo.py"
_COPY_GHCR_IMAGE = _REPO_ROOT / "scripts" / "copy_ghcr_image.sh"
_JUSTFILE = _REPO_ROOT / "justfile"
_RELEASE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release.yml"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _help_output(script: Path) -> str:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=_REPO_ROOT,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def test_config0_addon_help_documents_both_stages():
    help_text = _help_output(_CONFIG0_ADDON)
    assert "--stage" in help_text
    assert "ecr" in help_text
    assert "deploy" in help_text
    assert "--state-bucket" in help_text
    assert "--engine-name" in help_text


def test_register_repo_help_documents_registration_flags():
    help_text = _help_output(_REGISTER_REPO)
    for flag in (
        "--repo",
        "--trigger-id",
        "--account-alias",
        "--webhook-url",
        "--upstream-urls-json",
    ):
        assert flag in help_text


def test_api_caller_policy_entry_grants_exactly_plan_drift_report(monkeypatch):
    module = _load_module(_CONFIG0_ADDON, "config0_addon_under_test")
    role_arn = "arn:aws:iam::111122223333:role/config0-executor-remote"
    policy = module.build_api_caller_policy([role_arn], "sample-trigger")
    assert set(policy) == {role_arn}
    entry = policy[role_arn]
    assert entry["actions"] == ["plan", "drift", "report"]
    assert entry["trigger_ids"] == ["sample-trigger"]
    assert entry["binary_plan"] is False

    # The entry must round-trip through the runtime authorizer.
    from src.domain.run.api_authorization import ApiAuthorizationError, authorize_create_run

    monkeypatch.setenv("API_CALLER_POLICY_JSON", json.dumps(policy))
    event = {"requestContext": {"authorizer": {"iam": {"userArn": role_arn}}}}
    for action in ("plan", "drift", "report"):
        resolved = authorize_create_run(event, trigger_id="sample-trigger", action=action)
        assert action in resolved.actions
    with pytest.raises(ApiAuthorizationError):
        authorize_create_run(event, trigger_id="sample-trigger", action="apply")


def test_api_caller_policy_entry_rejects_non_role_arn():
    module = _load_module(_CONFIG0_ADDON, "config0_addon_arn_check")
    with pytest.raises(module.InstallError):
        module.build_api_caller_policy(["not-an-arn"], "trigger")
    with pytest.raises(module.InstallError):
        module.build_api_caller_policy(
            ["arn:aws:iam::111122223333:role/config0-executor-remote"], ""
        )


def test_config0_addon_never_touches_a_dynamodb_lock_table():
    text = _CONFIG0_ADDON.read_text(encoding="utf-8")
    assert 'client("dynamodb"' not in text
    assert "dynamodb_table" not in text
    assert "tf-locks" not in text
    assert "use_lockfile=true" in text
    # generate_backend.sh is called without the optional fifth lock-table argument.
    assert '"./scripts/generate_backend.sh", args.state_bucket, state_key, args.region, root]' in text


def _addon_recipe() -> str:
    text = _JUSTFILE.read_text(encoding="utf-8")
    return text.split("install-config0-addon:", 1)[1].split("\nuninstall:", 1)[0]


def test_install_config0_addon_recipe_composes_in_order():
    recipe = _addon_recipe()
    ecr = recipe.find("run_stage addon-ecr")
    copy = recipe.find("run_stage addon-image-copy")
    deploy = recipe.find("run_stage addon-deploy")
    register = recipe.find("run_stage addon-register")
    assert -1 not in (ecr, copy, deploy, register)
    assert ecr < copy < deploy < register
    assert "--stage ecr" in recipe
    assert "--stage deploy" in recipe
    assert "copy_ghcr_image.sh" in recipe
    assert "register_repo.py" in recipe
    assert "tf-locks" not in recipe


def test_install_config0_addon_journey_stops_at_first_failed_stage(tmp_path):
    """A failing ecr stage never reaches image copy, deploy, or registration."""
    recipe = _addon_recipe()
    body = "\n".join(
        line[4:]
        for line in recipe.splitlines()
        if line.startswith("    ")
    )
    body = body.replace("{{OPENCI_TF_REGION}}", "us-east-1").replace("{{OPENCI_TF_PROJECT}}", "openci-tf")

    (tmp_path / "scripts").mkdir()
    (tmp_path / "install").mkdir()
    (tmp_path / "scripts/phase_timing.sh").write_text(
        (_REPO_ROOT / "scripts/phase_timing.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "scripts/ssm_config.sh").write_text('#!/usr/bin/env bash\necho "stub-value"\n', encoding="utf-8")
    (tmp_path / "scripts/copy_ghcr_image.sh").write_text(
        '#!/usr/bin/env bash\ntouch copy-ran\n', encoding="utf-8"
    )
    (tmp_path / "install/config0_addon.py").write_text(
        "import sys\n"
        "if 'ecr' in sys.argv:\n"
        "    sys.exit(3)\n"
        "open('deploy-ran', 'w').close()\n",
        encoding="utf-8",
    )
    (tmp_path / "install/register_repo.py").write_text(
        "open('register-ran', 'w').close()\n", encoding="utf-8"
    )
    for script in ("scripts/ssm_config.sh", "scripts/copy_ghcr_image.sh"):
        (tmp_path / script).chmod(0o755)

    completed = subprocess.run(
        ["bash", "-c", body],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 3, completed.stderr
    assert "stopped at failed stage addon-ecr" in completed.stderr
    assert not (tmp_path / "copy-ran").exists()
    assert not (tmp_path / "deploy-ran").exists()
    assert not (tmp_path / "register-ran").exists()


def test_install_config0_addon_register_stage_stops_when_webhook_url_is_unreadable(tmp_path):
    """A failed tofu output never runs register_repo.py with an empty webhook URL."""
    recipe = _addon_recipe()
    body = "\n".join(line[4:] for line in recipe.splitlines() if line.startswith("    "))
    body = body.replace("{{OPENCI_TF_REGION}}", "us-east-1").replace("{{OPENCI_TF_PROJECT}}", "openci-tf")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "install").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "scripts/phase_timing.sh").write_text(
        (_REPO_ROOT / "scripts/phase_timing.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    stubs = {
        "scripts/ssm_config.sh": '#!/usr/bin/env bash\necho "stub-value"\n',
        "scripts/copy_ghcr_image.sh": "#!/usr/bin/env bash\n",
        "bin/tofu": "#!/usr/bin/env bash\nexit 9\n",
    }
    for script, text in stubs.items():
        (tmp_path / script).write_text(text, encoding="utf-8")
        (tmp_path / script).chmod(0o755)
    (tmp_path / "install/config0_addon.py").write_text("", encoding="utf-8")
    (tmp_path / "install/register_repo.py").write_text(
        "open('register-ran', 'w').close()\n", encoding="utf-8"
    )

    completed = subprocess.run(
        ["bash", "-c", body],
        cwd=tmp_path,
        env=os.environ | {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 9, completed.stderr
    assert "stopped at failed stage addon-register (rc=9)" in completed.stderr
    assert not (tmp_path / "register-ran").exists()


def _standalone_recipe() -> str:
    text = _JUSTFILE.read_text(encoding="utf-8")
    return text.split("install-standalone:", 1)[1].split("install-config0-addon:", 1)[0]


@pytest.mark.parametrize("failing", ["", "bootstrap", "engine"])
def test_install_standalone_journey_stops_at_first_failed_stage(tmp_path, failing):
    """A failed stage never reaches the stages after it; no failure runs all four."""
    body = "\n".join(line[4:] for line in _standalone_recipe().splitlines() if line.startswith("    "))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "scripts/phase_timing.sh").write_text(
        (_REPO_ROOT / "scripts/phase_timing.sh").read_text(encoding="utf-8"), encoding="utf-8"
    )
    just_stub = tmp_path / "bin/just"
    just_stub.write_text(
        f'#!/usr/bin/env bash\necho "$1" >> just-calls\n[ "$1" != "{failing}" ] || exit 3\n',
        encoding="utf-8",
    )
    just_stub.chmod(0o755)

    completed = subprocess.run(
        ["bash", "-c", body],
        cwd=tmp_path,
        env=os.environ | {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    stages = ["bootstrap", "foundation", "engine", "deploy"]
    calls = (tmp_path / "just-calls").read_text(encoding="utf-8").split()
    if not failing:
        assert completed.returncode == 0, completed.stderr
        assert calls == stages
        assert "install complete" in completed.stdout
        return
    assert calls == stages[: stages.index(failing) + 1]
    assert completed.returncode == 3, completed.stderr
    assert f"install stopped at failed stage {failing} (rc=3); later stages did not run" in completed.stderr
    assert "<< install total FAILED after " in completed.stderr
    assert "install complete" not in completed.stdout


def test_standalone_install_recipe_is_unchanged_default():
    text = _JUSTFILE.read_text(encoding="utf-8")
    standalone = _standalone_recipe()
    for phase in ("bootstrap", "foundation", "engine", "deploy"):
        assert f"run_stage {phase} just {phase}" in standalone
    install = text.split("install *ARGS:", 1)[1].split("install-standalone:", 1)[0]
    assert 'MODE="standalone"' in install
    assert "config0-addon" in install


def test_deploy_root_supports_config0_addon_inputs():
    variables = (_REPO_ROOT / "infra/deploy/variables.tf").read_text(encoding="utf-8")
    data = (_REPO_ROOT / "infra/deploy/data.tf").read_text(encoding="utf-8")
    main = (_REPO_ROOT / "infra/deploy/main.tf").read_text(encoding="utf-8")
    for variable in ("install_mode", "state_bucket_name", "engine_name"):
        assert f'variable "{variable}"' in variables
    assert "use_lock_table" not in data
    assert "aws_dynamodb_table" not in data
    assert "lock_table_arn" not in main
    assert 'target_account_wildcard = var.install_mode == "config0-addon"' in main
    assert "${local.engine_name}-codebuild" in main
    assert "${local.engine_name}-worker" in main
    assert 'module "hub_executor_poweruser"' in main
    assert 'var.install_mode == "config0-addon" ? 1 : 0' in main
    assert 'source                   = "../modules/executor-poweruser"' in main


def test_hub_setup_pattern_trust_matches_executor_roles():
    hub_main = (_REPO_ROOT / "infra/modules/hub-setup/main.tf").read_text(encoding="utf-8")
    assert "arn:aws:iam::*:role/${var.role_prefix}-executor-*" in hub_main
    assert "var.target_account_wildcard" in hub_main


def test_release_workflow_publishes_ghcr_image_with_digest_and_exact_source():
    workflow = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert "ghcr.io" in workflow
    assert "scripts/image_tag.sh" in workflow
    assert "RepoDigests" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert 'test "$source_sha" = "$GITHUB_SHA"' in workflow
    assert "OpenCI-TF image:" in workflow
    assert "OpenCI-TF tag:" in workflow
    assert "OpenCI-TF source commit:" in workflow
    assert '--target "${{ steps.source.outputs.sha }}"' in workflow


def test_release_gates_on_anonymous_pull_through_the_installers_real_consumer():
    workflow = _RELEASE_WORKFLOW.read_text(encoding="utf-8")
    verify = workflow.index("Verify the image is anonymously pullable")
    release = workflow.index("Create or update the release with the digest")
    assert verify < release
    assert 'DOCKER_CONFIG="$anonymous_docker_config" ./scripts/copy_ghcr_image.sh' in workflow
    assert '--ghcr-image "${{ steps.push.outputs.digest }}" --verify-public-only' in workflow


def test_public_pull_verification_uses_real_copy_script_without_aws(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "docker").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$MOCK_CALLS"\n', encoding="utf-8"
    )
    (bin_dir / "aws").write_text(
        '#!/usr/bin/env bash\necho "AWS must not be called" >&2\nexit 97\n', encoding="utf-8"
    )
    for command in ("docker", "aws"):
        (bin_dir / command).chmod(0o755)
    image = "ghcr.io/config0-hub/openci-tf@sha256:" + "a" * 64
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["MOCK_CALLS"] = str(calls)
    completed = subprocess.run(
        [str(_COPY_GHCR_IMAGE), "--ghcr-image", image, "--verify-public-only"],
        capture_output=True,
        text=True,
        check=False,
        cwd=_REPO_ROOT,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == [f"pull {image}"]
    assert f"verified anonymous pull of {image}" in completed.stdout


@pytest.mark.parametrize("matches", [True, False])
def test_copy_ghcr_image_preserves_manifest_and_checks_ecr_tag(tmp_path: Path, matches: bool) -> None:
    digest = "sha256:" + "a" * 64
    image = f"ghcr.io/config0-hub/openci-tf@{digest}"
    actual = digest if matches else "sha256:" + "b" * 64
    tag = (_REPO_ROOT / "IMAGE_VERSION").read_text().strip()
    registry = "111122223333.dkr.ecr.us-west-2.amazonaws.com"
    target = f"{registry}/sample-project:{tag}"
    stubs = {
        "docker": '''#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> calls
if [[ $1 == login ]]; then read -r password; fi
''',
        "aws": '''#!/usr/bin/env bash
printf 'aws %s\\n' "$*" >> calls
case "$1 $2" in
  "sts get-caller-identity") echo 111122223333 ;;
  "ecr get-login-password") echo stub-password ;;
  "ecr describe-images") echo "$ECR_DIGEST" ;;
  *) exit 97 ;;
esac
''',
    }
    for command, script in stubs.items():
        (tmp_path / command).write_text(script)
        (tmp_path / command).chmod(0o755)

    completed = subprocess.run(
        [str(_COPY_GHCR_IMAGE), "--ghcr-image", image, "--region", "us-west-2", "--project", "sample-project"],
        cwd=tmp_path,
        env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}", "ECR_DIGEST": actual},
        capture_output=True,
        text=True,
        check=False,
    )
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[-2:] == [
        f"docker buildx imagetools create --prefer-index=false --tag {target} {image}",
        f"aws ecr describe-images --region us-west-2 --repository-name sample-project "
        f"--image-ids imageTag={tag} --query imageDetails[0].imageDigest --output text",
    ]
    if matches:
        assert completed.returncode == 0, completed.stderr
        assert f"copied {image} -> {target}" in completed.stdout
    else:
        assert completed.returncode != 0
        assert digest in completed.stderr and actual in completed.stderr
        assert "copied " not in completed.stdout


class _FakeGitHub:
    """Records calls; serves canned hook listings."""

    def __init__(self, hooks):
        self.hooks = hooks
        self.calls = []

    def request(self, method, path, body=None, *, ok_status=(200, 201)):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/hooks?per_page=100"):
            return self.hooks
        if method == "POST" and path.endswith("/hooks"):
            return {"id": 4242}
        return {}


def _register_module():
    return _load_module(_REGISTER_REPO, "register_repo_under_test")


def test_reconcile_webhook_creates_then_reconciles():
    module = _register_module()
    args = SimpleNamespace(repo="owner/sample-target-repo", trigger_id="trig", webhook_url="https://api.example.com/webhook")

    fresh = _FakeGitHub(hooks=[])
    assert module.reconcile_webhook(fresh, args, "secret") == (4242, True, None)
    created = [call for call in fresh.calls if call[0] == "POST"]
    assert created and created[0][2]["config"]["url"] == "https://api.example.com/webhook/trig"

    existing_hook = {
        "id": 7,
        "active": False,
        "events": ["push"],
        "config": {"url": "https://api.example.com/webhook/trig", "content_type": "form"},
    }
    existing = _FakeGitHub(hooks=[existing_hook])
    assert module.reconcile_webhook(existing, args, "secret") == (
        7,
        False,
        {
            "active": False,
            "events": ["push"],
            "config": {"url": "https://api.example.com/webhook/trig", "content_type": "form"},
        },
    )
    patched = [call for call in existing.calls if call[0] == "PATCH"]
    assert patched and patched[0][1].endswith("/hooks/7")


def test_register_repo_settings_item_matches_shell_registration_shape():
    module = _register_module()

    class _FakeDynamo:
        def __init__(self):
            self.items = []

        def put_item(self, TableName, Item):
            self.items.append((TableName, Item))

    args = SimpleNamespace(
        repo="owner/sample-target-repo",
        trigger_id="trig",
        git_url="https://github.com/owner/sample-target-repo.git",
        github_token_ssm="/openci-tf/clone-token/owner-sample-target-repo-control",
        upstream_urls_json=json.dumps(
            {"tofu:1.12.6": "https://github.com/opentofu/opentofu/releases/download/v1.12.6/tofu_1.12.6_linux_amd64.tar.gz"}
        ),
        region="us-east-1",
        table="openci-tf-settings",
        infracost_api_key_ssm="",
        require_approval=False,
        auto_plan=None,
    )
    dynamo = _FakeDynamo()
    module.apply_repo_settings(dynamo, args, "/openci-tf/install/openci-tf/webhook_secret")
    (table, item), = dynamo.items
    assert table == "openci-tf-settings"
    assert item["pk"] == {"S": "repo"}
    assert item["sk"] == {"S": "trig"}
    assert item["webhook_secret_ssm"] == {"S": "/openci-tf/install/openci-tf/webhook_secret"}
    assert item["upstream_urls"]["M"]["tofu:1.12.6"]["S"].startswith("https://")


def _upstream_url_registration(upstream_urls: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        repo="owner/sample-target-repo",
        trigger_id="trig",
        git_url="https://github.com/owner/sample-target-repo.git",
        github_token_ssm="/openci-tf/clone-token/owner-sample-target-repo-control",
        upstream_urls_json=json.dumps(upstream_urls),
        region="us-east-1",
        table="openci-tf-settings",
        infracost_api_key_ssm="",
        require_approval=False,
        auto_plan=None,
    )


@pytest.mark.parametrize("key", ["tfsec:9.9.9", "opa:1.23.1", "tofu:1.9.0", "tofu:latest", "tofu"])
def test_register_repo_rejects_unpinned_tool_and_malformed_runtime_keys(key):
    module = _register_module()
    args = _upstream_url_registration({key: "https://example.com/x.tar.gz"})
    with pytest.raises(module.RegistrationError, match="upstream-urls-json key"):
        module.apply_repo_settings(object(), args, "/openci-tf/install/openci-tf/webhook_secret")


def test_register_repo_accepts_pinned_opa_and_runtime_keys_outside_the_old_pinned_list():
    module = _register_module()
    urls = {
        "opa:1.23.2": "https://github.com/open-policy-agent/opa/releases/download/v1.23.2/opa_linux_amd64_static",
        "tofu:1.11.14": "https://github.com/opentofu/opentofu/releases/download/v1.11.14/tofu_1.11.14_linux_amd64.tar.gz",
        "terraform:1.11.4": "https://releases.hashicorp.com/terraform/1.11.4/terraform_1.11.4_linux_amd64.zip",
    }

    class _FakeDynamo:
        def __init__(self):
            self.items = []

        def put_item(self, TableName, Item):
            self.items.append(Item)

    dynamo = _FakeDynamo()
    module.apply_repo_settings(dynamo, _upstream_url_registration(urls), "/openci-tf/install/openci-tf/webhook_secret")
    (item,) = dynamo.items
    assert {key: value["S"] for key, value in item["upstream_urls"]["M"].items()} == urls


class _FakeSsm:
    def __init__(self, parameters=None, fail_put=False):
        self.parameters = dict(parameters or {})
        self.keys = dict.fromkeys(self.parameters, "alias/aws/ssm")
        self.fail_put = fail_put
        self.exceptions = SimpleNamespace(ParameterNotFound=KeyError)

    def get_parameter(self, Name, WithDecryption=False):
        if Name not in self.parameters:
            raise KeyError(Name)
        return {"Parameter": {"Value": self.parameters[Name]}}

    def put_parameter(self, Name, Value, Type, Overwrite=False, KeyId="alias/aws/ssm", Tier="Standard"):
        if self.fail_put:
            raise RuntimeError("ssm put_parameter failed")
        assert Overwrite or Name not in self.parameters
        self.parameters[Name] = Value
        self.keys[Name] = KeyId

    def get_paginator(self, operation):
        assert operation == "describe_parameters"

        def paginate(ParameterFilters):
            ((name,),) = [parameter_filter["Values"] for parameter_filter in ParameterFilters]
            # AWS can answer a filtered call with an empty page before the match.
            return [{"Parameters": []}, {"Parameters": [{"Name": name, "KeyId": self.keys[name], "Tier": "Standard"}]}]

        return SimpleNamespace(paginate=paginate)


class _FakeDynamoDb:
    def __init__(self, items=None):
        self.items = dict(items or {})
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        return {
            "Items": [
                item
                for (pk, _), item in self.items.items()
                if pk == "repo"
            ]
        }

    @staticmethod
    def _key(key_or_item):
        return (key_or_item["pk"]["S"], key_or_item["sk"]["S"])

    def get_item(self, TableName, Key, ConsistentRead=False):
        assert ConsistentRead
        self.calls.append(("get_item", Key))
        item = self.items.get(self._key(Key))
        return {"Item": item} if item is not None else {}

    def put_item(self, TableName, Item):
        self.calls.append(("put_item", Item))
        self.items[self._key(Item)] = Item

    def delete_item(self, TableName, Key):
        self.calls.append(("delete_item", Key))
        self.items.pop(self._key(Key), None)


def _register_args(**overrides):
    args = SimpleNamespace(
        repo="owner/sample-target-repo",
        trigger_id="trig",
        account_alias="hub-111122223333",
        git_url="https://github.com/owner/sample-target-repo.git",
        github_token_ssm="/openci-tf/clone-token/owner-sample-target-repo-control",
        webhook_url="https://api.example.com/webhook",
        upstream_urls_json=json.dumps(
            {"tofu:1.12.6": "https://github.com/opentofu/opentofu/releases/download/v1.12.6/tofu_1.12.6_linux_amd64.tar.gz"}
        ),
        region="us-east-1",
        project_name="openci-tf",
        table="openci-tf-settings",
        infracost_api_key_ssm="",
        require_approval=False,
        auto_plan=None,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_hub_alias_producer_round_trips_through_real_alias_consumer(monkeypatch):
    from boto3.dynamodb.types import TypeDeserializer
    from src.domain.accounts import aliases

    module = _register_module()
    args = _register_args()
    typed_item = module.account_alias_item(args, "111122223333")
    deserializer = TypeDeserializer()
    item = {
        key: deserializer.deserialize(value)
        for key, value in typed_item.items()
    }
    monkeypatch.setattr(aliases, "get_account_alias", lambda alias: item)

    loaded = aliases.load_account_alias(args.account_alias)

    assert loaded.account_id == "111122223333"
    assert loaded.role_name == "openci-tf-executor-readonly"
    assert loaded.poweruser_role_name == "openci-tf-executor-poweruser"
    assert loaded.external_id == module.derive_external_id(
        "111122223333", "111122223333"
    )
    assert loaded.enable_apply is True


def test_different_repository_is_rejected_before_registration():
    module = _register_module()
    existing = {
        "pk": {"S": "repo"},
        "sk": {"S": "old-trigger"},
        "repo_name": {"S": "owner/old-repo"},
    }
    dynamodb = _FakeDynamoDb({("repo", "old-trigger"): existing})

    with pytest.raises(module.RegistrationError, match="remove that add-on"):
        module.require_repo_compatible(
            dynamodb, "openci-tf-settings", "owner/new-repo"
        )


def test_main_runs_comment_probe_before_any_activation(monkeypatch):
    """The probe must pass before the settings row, webhook, or hook id are written."""
    module = _register_module()
    order = []
    monkeypatch.setattr(module, "comment_probe", lambda github, args: order.append("probe"))
    monkeypatch.setattr(module, "get_or_create_secret", lambda ssm, path, key_id: (order.append("secret"), "s")[1])
    monkeypatch.setattr(module, "apply_repo_settings", lambda dynamodb, args, path, prior: order.append("settings"))
    monkeypatch.setattr(module, "reconcile_webhook", lambda github, args, secret, **kw: (order.append("webhook"), (1, True, None))[1])
    monkeypatch.setattr(module, "record_hook_id", lambda ssm, args, hook_id: (order.append("record"), "p")[1])

    dynamodb = _FakeDynamoDb()
    fake_boto3 = SimpleNamespace(
        client=lambda name, region_name: (
            _FakeSsm(
                {"/openci-tf/clone-token/owner-sample-target-repo-control": "token"}
            )
            if name == "ssm"
            else SimpleNamespace(
                get_caller_identity=lambda: {"Account": "111122223333"}
            )
            if name == "sts"
            else dynamodb
        )
    )
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    rc = module.main(
        [
            "--repo", "owner/sample-target-repo",
            "--trigger-id", "trig",
            "--account-alias", "hub-111122223333",
            "--webhook-url", "https://api.example.com/webhook",
            "--upstream-urls-json", json.dumps({"tofu:1.12.6": "https://example.com/tofu.tar.gz"}),
            "--region", "us-east-1",
        ]
    )
    assert rc == 0
    assert order == ["probe", "secret", "settings", "webhook", "record"]
    assert ("account", "hub-111122223333") in dynamodb.items


def test_registration_keeps_credentials_under_the_foundation_key(capsys):
    module = _register_module()
    key = "alias/openci-tf-foundation"
    ssm = _FakeSsm({"/openci-tf/clone-token/r-control": "token", "/reused": "old-secret"})

    module.protect_parameter(ssm, "/openci-tf/clone-token/r-control", key)
    generated = module.get_or_create_secret(ssm, "/generated", key)

    assert module.get_or_create_secret(ssm, "/reused", key) == "old-secret"
    assert set(ssm.keys.values()) == {key}
    assert ssm.parameters == {
        "/openci-tf/clone-token/r-control": "token", "/reused": "old-secret", "/generated": generated,
    }
    ssm.fail_put = True
    module.protect_parameter(ssm, "/reused", key)
    output = capsys.readouterr().out
    assert not any(value in output for value in ("token\n", "old-secret", generated))


def test_main_failed_probe_never_activates(monkeypatch):
    module = _register_module()
    touched = []
    monkeypatch.setattr(
        module,
        "comment_probe",
        lambda github, args: (_ for _ in ()).throw(module.RegistrationError("probe failed")),
    )
    monkeypatch.setattr(module, "apply_repo_settings", lambda *a: touched.append("settings"))
    monkeypatch.setattr(module, "reconcile_webhook", lambda *a, **kw: touched.append("webhook"))
    monkeypatch.setattr(module, "record_hook_id", lambda *a: touched.append("record"))
    dynamodb = _FakeDynamoDb()
    fake_boto3 = SimpleNamespace(
        client=lambda name, region_name: (
            _FakeSsm(
                {"/openci-tf/clone-token/owner-sample-target-repo-control": "token"}
            )
            if name == "ssm"
            else SimpleNamespace(
                get_caller_identity=lambda: {"Account": "111122223333"}
            )
            if name == "sts"
            else dynamodb
        )
    )
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    with pytest.raises(module.RegistrationError, match="probe failed"):
        module.main(
            [
                "--repo", "owner/sample-target-repo",
                "--trigger-id", "trig",
                "--account-alias", "hub-111122223333",
                "--webhook-url", "https://api.example.com/webhook",
                "--upstream-urls-json", json.dumps({"tofu:1.12.6": "https://example.com/tofu.tar.gz"}),
                "--region", "us-east-1",
            ]
        )
    assert touched == []


def test_activate_registration_rolls_back_on_late_failure():
    """record_hook_id failing removes the new hook and the fresh settings row."""
    module = _register_module()
    args = _register_args()
    github = _FakeGitHub(hooks=[])
    ssm = _FakeSsm(fail_put=True)
    dynamodb = _FakeDynamoDb()

    with pytest.raises(RuntimeError, match="ssm put_parameter failed"):
        module.activate_registration(
            github,
            ssm,
            dynamodb,
            args,
            "secret",
            "/openci-tf/install/openci-tf/webhook_secret",
            "111122223333",
        )
    deletes = [call for call in github.calls if call[0] == "DELETE"]
    assert deletes and deletes[0][1].endswith("/hooks/4242")
    assert ("delete_item", {"pk": {"S": "repo"}, "sk": {"S": "trig"}}) in dynamodb.calls
    assert ("repo", "trig") not in dynamodb.items
    assert ("account", "hub-111122223333") not in dynamodb.items


def test_activate_registration_restores_prior_settings_row_on_late_failure():
    module = _register_module()
    args = _register_args()
    prior = {"pk": {"S": "repo"}, "sk": {"S": "trig"}, "repo_name": {"S": "owner/old-repo"}}
    prior_account = {
        "pk": {"S": "account"},
        "sk": {"S": "hub-111122223333"},
        "account_id": {"S": "999900001111"},
    }
    prior_hook = {
        "id": 7,
        "active": False,
        "events": ["push"],
        "config": {"url": "https://api.example.com/webhook/trig", "content_type": "form"},
    }
    github = _FakeGitHub(hooks=[prior_hook])
    ssm = _FakeSsm(fail_put=True)
    dynamodb = _FakeDynamoDb(
        {
            ("repo", "trig"): prior,
            ("account", "hub-111122223333"): prior_account,
        }
    )

    with pytest.raises(RuntimeError, match="ssm put_parameter failed"):
        module.activate_registration(
            github,
            ssm,
            dynamodb,
            args,
            "secret",
            "/openci-tf/install/openci-tf/webhook_secret",
            "111122223333",
        )
    # Pre-existing hook is reconciled, never deleted.
    assert not [call for call in github.calls if call[0] == "DELETE"]
    # The pre-existing hook is patched back to its prior active flag, events, and config.
    patches = [call for call in github.calls if call[0] == "PATCH" and call[1].endswith("/hooks/7")]
    assert len(patches) == 2
    restore_body = patches[-1][2]
    assert restore_body == {
        "active": False,
        "events": ["push"],
        "config": {"url": "https://api.example.com/webhook/trig", "content_type": "form"},
    }
    assert dynamodb.items[("repo", "trig")] == prior
    assert dynamodb.items[("account", "hub-111122223333")] == prior_account


def test_reconcile_webhook_snapshot_round_trips_prior_state():
    """Patching the snapshot back yields exactly the hook's pre-reconcile fields."""
    module = _register_module()
    args = SimpleNamespace(repo="owner/sample-target-repo", trigger_id="trig", webhook_url="https://api.example.com/webhook")
    prior_fields = {
        "active": False,
        "events": ["push", "release"],
        "config": {"url": "https://api.example.com/webhook/trig", "content_type": "form", "insecure_ssl": "1"},
    }
    github = _FakeGitHub(hooks=[{"id": 7, **prior_fields}])

    hook_id, created, snapshot = module.reconcile_webhook(github, args, "secret")
    assert (hook_id, created) == (7, False)
    assert snapshot == prior_fields

    github.request("PATCH", f"/repos/{args.repo}/hooks/{hook_id}", snapshot)
    restore_body = github.calls[-1][2]
    assert restore_body == prior_fields


class _ProbeGitHub:
    """Serves the probe flow; optionally starts as an empty repository."""

    def __init__(self, fail_on=None, *, empty=False):
        self.fail_on = fail_on
        self.empty = empty
        self.calls = []

    def request(self, method, path, body=None, *, ok_status=(200, 201)):
        self.calls.append((method, path))
        if self.fail_on and self.fail_on in path and method == "POST":
            raise RuntimeError(f"forced failure at {path}")
        if method == "GET" and path == "/repos/owner/sample-target-repo":
            return {"default_branch": "main", "size": 0 if self.empty else 1}
        if method == "PUT" and path.endswith("/contents/.openci_tf/.gitkeep"):
            return {"commit": {"sha": "initial123"}}
        if method == "GET" and "git/ref/heads/main" in path:
            return {"object": {"sha": "abc123"}}
        if method == "POST" and path.endswith("/pulls"):
            return {"number": 5}
        if method == "POST" and "/comments" in path:
            return {"id": 9}
        return {}

    def exists(self, path, *, missing=(404,)):
        self.calls.append(("EXISTS", path))
        if "git/ref/heads/main" in path and not self.empty:
            return self.request("GET", path)
        return None


def test_empty_repository_is_initialized_before_the_real_probe_flow():
    module = _register_module()
    args = _register_args()
    github = _ProbeGitHub(empty=True)

    module.comment_probe(github, args)

    init_call = (
        "PUT",
        "/repos/owner/sample-target-repo/contents/.openci_tf/.gitkeep",
    )
    branch_call = (
        "POST",
        "/repos/owner/sample-target-repo/git/refs",
    )
    assert init_call in github.calls
    assert github.calls.index(init_call) < github.calls.index(branch_call)
    assert (
        "GET",
        "/repos/owner/sample-target-repo/git/ref/heads/main",
    ) not in github.calls


def test_comment_probe_cleans_up_branch_and_pr_on_failure():
    module = _register_module()
    args = _register_args()
    github = _ProbeGitHub(fail_on="/comments")

    with pytest.raises(RuntimeError, match="forced failure"):
        module.comment_probe(github, args)
    assert ("PATCH", "/repos/owner/sample-target-repo/pulls/5") in github.calls
    assert (
        "DELETE",
        "/repos/owner/sample-target-repo/git/refs/heads/openci-tf-register-probe-trig",
    ) in github.calls


class _FakeRepoGitHub:
    """Serves repository metadata, refs, and contents for repository_base."""

    def __init__(self, module, *, size, head_sha, gitkeep_sha=None, ref_status=404):
        self.module = module
        self.size = size
        self.head_sha = head_sha
        self.gitkeep_sha = gitkeep_sha
        self.ref_status = ref_status
        self.calls = []

    def _fail(self, method, path, code):
        raise self.module.RegistrationError(f"GitHub {method} {path} failed with HTTP {code}: {{}}")

    def request(self, method, path, body=None, *, ok_status=(200, 201)):
        self.calls.append((method, path, body))
        if method == "GET" and path == "/repos/owner/sample-target-repo":
            return {"default_branch": "main", "size": self.size}
        if method == "GET" and path == "/repos/owner/sample-target-repo/git/ref/heads/main":
            if self.head_sha is None:
                self._fail(method, path, self.ref_status)
            return {"object": {"sha": self.head_sha}}
        if method == "GET" and path == "/repos/owner/sample-target-repo/contents/.openci_tf/.gitkeep":
            if self.gitkeep_sha is None:
                self._fail(method, path, 404)
            return {"sha": self.gitkeep_sha}
        if method == "PUT" and path == "/repos/owner/sample-target-repo/contents/.openci_tf/.gitkeep":
            if self.gitkeep_sha is not None and "sha" not in (body or {}):
                self._fail(method, path, 422)
            return {"commit": {"sha": "bootstrap-sha"}}
        raise AssertionError(f"unexpected call {method} {path}")

    exists = None  # replaced per instance below


def _repo_github(**kwargs):
    module = _register_module()
    fake = _FakeRepoGitHub(module, **kwargs)
    fake.exists = lambda path, *, missing=(404,): module.GitHub.exists(fake, path, missing=missing)
    return fake


def test_repository_base_skips_bootstrap_when_gitkeep_already_exists():
    """Re-registration: GitHub still reports size 0 for a repo holding only the
    bootstrap .gitkeep; the default branch head is the truth and no PUT happens."""
    module = _register_module()
    github = _repo_github(size=0, head_sha="head-1", gitkeep_sha="blob-1")

    assert module.repository_base(github, "owner/sample-target-repo") == ("main", "head-1")
    assert [call for call in github.calls if call[0] == "PUT"] == []


def test_repository_base_bootstraps_only_a_repo_without_any_commit():
    module = _register_module()
    for ref_status in (404, 409):
        github = _repo_github(size=0, head_sha=None, ref_status=ref_status)
        assert module.repository_base(github, "owner/sample-target-repo") == ("main", "bootstrap-sha")
        puts = [call for call in github.calls if call[0] == "PUT"]
        assert len(puts) == 1 and "sha" not in puts[0][2]


def test_repository_base_uses_head_for_a_populated_repo():
    module = _register_module()
    github = _repo_github(size=12, head_sha="head-2")
    assert module.repository_base(github, "owner/sample-target-repo") == ("main", "head-2")
    assert [call for call in github.calls if call[0] == "PUT"] == []


def test_reconcile_webhook_patches_hook_recorded_in_ssm_even_when_url_changed():
    """The v1.03 URL fix changes full_url; the hook from the prior release must be
    patched in place (found by the stored hook id), not duplicated."""
    module = _register_module()
    args = SimpleNamespace(repo="owner/sample-target-repo", trigger_id="trig", webhook_url="https://api.example.com/webhook")
    old_hook = {"id": 9, "active": True, "events": ["issue_comment", "pull_request"], "config": {"url": "https://old.example.com/webhook/trig"}}
    github = _FakeGitHub(hooks=[old_hook])

    hook_id, created, prior = module.reconcile_webhook(github, args, "secret", stored_hook_id=9)

    assert (hook_id, created) == (9, False)
    assert prior["config"]["url"] == "https://old.example.com/webhook/trig"
    assert [call for call in github.calls if call[0] == "POST"] == []
    patched = [call for call in github.calls if call[0] == "PATCH"]
    assert patched[0][1].endswith("/hooks/9")
    assert patched[0][2]["config"]["url"] == "https://api.example.com/webhook/trig"


def test_reconcile_webhook_matches_double_slash_url_from_older_release():
    module = _register_module()
    args = SimpleNamespace(repo="owner/sample-target-repo", trigger_id="trig", webhook_url="https://api.example.com/webhook")
    broken_hook = {"id": 11, "active": True, "events": ["push"], "config": {"url": "https://api.example.com//webhook/trig"}}
    github = _FakeGitHub(hooks=[broken_hook])

    hook_id, created, _ = module.reconcile_webhook(github, args, "secret")

    assert (hook_id, created) == (11, False)
    assert [call for call in github.calls if call[0] == "POST"] == []
    patched = [call for call in github.calls if call[0] == "PATCH"]
    assert patched[0][2]["config"]["url"] == "https://api.example.com/webhook/trig"


def test_reconcile_webhook_ignores_unrelated_hooks():
    module = _register_module()
    args = SimpleNamespace(repo="owner/sample-target-repo", trigger_id="trig", webhook_url="https://api.example.com/webhook")
    other = {"id": 3, "active": True, "events": ["push"], "config": {"url": "https://other.example.com/webhook/trig2"}}
    github = _FakeGitHub(hooks=[other])

    assert module.reconcile_webhook(github, args, "secret", stored_hook_id=99) == (4242, True, None)
    assert [call for call in github.calls if call[0] == "PATCH"] == []


def test_stored_hook_id_reads_ssm_or_none():
    module = _register_module()
    args = _register_args()
    assert module.stored_hook_id(_FakeSsm(), args) is None
    assert module.stored_hook_id(_FakeSsm({"/openci-tf/install/openci-tf/webhook_hook_id": "9"}), args) == 9
    with pytest.raises(module.RegistrationError, match="not an integer"):
        module.stored_hook_id(_FakeSsm({"/openci-tf/install/openci-tf/webhook_hook_id": "nine"}), args)


def test_activate_registration_second_run_converges_without_new_hook():
    """A second registration over a live one upserts the settings rows, patches
    the recorded hook, and rewrites the same hook id."""
    module = _register_module()
    args = _register_args()
    live_hook = {"id": 9, "active": True, "events": ["issue_comment", "pull_request"], "config": {"url": "https://api.example.com//webhook/trig"}}
    github = _FakeGitHub(hooks=[live_hook])
    ssm = _FakeSsm({"/openci-tf/install/openci-tf/webhook_hook_id": "9"})
    dynamodb = _FakeDynamoDb(
        {
            ("repo", "trig"): {"pk": {"S": "repo"}, "sk": {"S": "trig"}, "repo_name": {"S": "owner/sample-target-repo"}},
            ("account", "hub-111122223333"): module.account_alias_item(args, "111122223333"),
        }
    )

    hook_id = module.activate_registration(
        github, ssm, dynamodb, args, "secret", "/openci-tf/install/openci-tf/webhook_secret", "111122223333"
    )

    assert hook_id == 9
    assert ssm.parameters["/openci-tf/install/openci-tf/webhook_hook_id"] == "9"
    assert [call for call in github.calls if call[0] in ("POST", "DELETE")] == []
    assert set(dynamodb.items) == {("repo", "trig"), ("account", "hub-111122223333")}
    assert dynamodb.items[("repo", "trig")]["repo_name"] == {"S": "owner/sample-target-repo"}


@pytest.mark.parametrize(
    "prior_review, prior_apply, request_review, expected_review, expected_apply",
    [
        (True, False, False, True, False),
        (False, True, True, True, True),
        (None, None, False, None, False),  # Legacy account rows default to disabled.
    ],
)
def test_repeat_registration_keeps_operator_gates(
    prior_review, prior_apply, request_review, expected_review, expected_apply
):
    module = _register_module()
    args = _register_args(require_approval=request_review)
    repo = {"pk": {"S": "repo"}, "sk": {"S": args.trigger_id}, "repo_name": {"S": args.repo}}
    account = module.account_alias_item(args, "111122223333")
    if prior_review is not None:
        repo["require_approval"] = {"BOOL": prior_review}
    if prior_apply is None:
        del account["enable_apply"]
    else:
        account["enable_apply"] = {"BOOL": prior_apply}
    repo_key = ("repo", args.trigger_id)
    account_key = ("account", args.account_alias)
    dynamodb = _FakeDynamoDb({repo_key: repo, account_key: account})
    github = _FakeGitHub(hooks=[{"id": 9, "config": {"url": f"{args.webhook_url}/{args.trigger_id}"}}])

    hook_id = module.activate_registration(
        github, _FakeSsm(), dynamodb, args, "secret", "/openci-tf/install/openci-tf/webhook_secret", "111122223333"
    )

    assert hook_id == 9
    assert [call[0] for call in github.calls] == ["GET", "PATCH"]
    assert (
        dynamodb.items[repo_key].get("require_approval", {}).get("BOOL"),
        dynamodb.items[account_key]["enable_apply"]["BOOL"],
    ) == (expected_review, expected_apply)


def test_registration_defaults_are_scoped_to_each_binding():
    module = _register_module()
    args = _register_args()
    dynamodb = _FakeDynamoDb()

    def register():
        module.activate_registration(
            _FakeGitHub(hooks=[]), _FakeSsm(), dynamodb, args, "secret",
            "/openci-tf/install/openci-tf/webhook_secret", "111122223333",
        )

    register()
    repo = dynamodb.items[("repo", args.trigger_id)]
    account = dynamodb.items[("account", args.account_alias)]
    assert "require_approval" not in repo
    assert account["enable_apply"] == {"BOOL": True}

    repo["require_approval"] = {"BOOL": True}
    account["account_id"] = {"S": "999900001111"}
    account["enable_apply"] = {"BOOL": False}
    register()
    assert dynamodb.items[("repo", args.trigger_id)]["require_approval"] == {"BOOL": True}
    assert dynamodb.items[("account", args.account_alias)]["enable_apply"] == {"BOOL": True}

    dynamodb.items[("account", args.account_alias)]["enable_apply"] = {"BOOL": False}
    args.trigger_id = "new-trigger"
    register()
    assert "require_approval" not in dynamodb.items[("repo", args.trigger_id)]
    assert dynamodb.items[("account", args.account_alias)]["enable_apply"] == {"BOOL": False}


@pytest.mark.parametrize(
    ("prior", "flag", "expected"),
    [
        (None, None, False),
        (None, "on", True),
        ({}, None, False),  # A row from before the setting stays off after an upgrade.
        ({"auto_plan": {"BOOL": True}}, None, True),
        ({"auto_plan": {"BOOL": False}}, None, False),
        ({"auto_plan": {"BOOL": True}}, "off", False),
        ({"auto_plan": {"BOOL": True}, "repo_name": {"S": "owner/other"}}, None, False),
    ],
)
def test_addon_auto_plan_is_off_until_the_operator_turns_it_on(prior, flag, expected):
    module = _register_module()
    args = _register_args(auto_plan=flag)
    dynamodb = _FakeDynamoDb()
    row = None if prior is None else {"repo_name": {"S": args.repo}, **prior}

    module.apply_repo_settings(dynamodb, args, "/openci-tf/install/openci-tf/webhook_secret", row)

    assert dynamodb.items[("repo", args.trigger_id)]["auto_plan"] == {"BOOL": expected}


def test_main_refuses_a_github_app_credential_before_any_change(monkeypatch):
    module = _register_module()
    monkeypatch.setattr(module, "GitHub", lambda _token: pytest.fail("the key was used as a token"))
    dynamodb = _FakeDynamoDb()
    ssm = _FakeSsm({"/openci-tf/clone-token/owner-sample-target-repo-control": '{"private_key":"PRIVATE"}'})
    clients = {
        "ssm": ssm,
        "dynamodb": dynamodb,
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": "111122223333"}),
    }
    monkeypatch.setitem(
        sys.modules, "boto3", SimpleNamespace(client=lambda name, region_name: clients[name])
    )

    with pytest.raises(module.RegistrationError, match="needs a personal access token") as refused:
        module.main(
            [
                "--repo", "owner/sample-target-repo",
                "--trigger-id", "trig",
                "--account-alias", "hub-111122223333",
                "--webhook-url", "https://api.example.com/webhook",
                "--upstream-urls-json", json.dumps({"tofu:1.12.6": "https://example.com/tofu.tar.gz"}),
                "--region", "us-east-1",
            ]
        )

    assert "PRIVATE" not in str(refused.value)
    assert dynamodb.items == {}
