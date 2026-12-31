# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who can read the controller's stored credentials, from the rendered IAM policies.

Each module is planned offline against a mock AWS provider, so these checks see the
policy Terraform would send to IAM and not a copy of it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.domain.accounts.target_session import render_target_session_policy
from tests.unit.iam_policy_evaluator import evaluate_inline_policy, is_explicitly_denied

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HUB = "111111111111"
_TARGET = "222222222222"
_REGION = "us-east-1"
_FOUNDATION_KEY = f"arn:aws:kms:{_REGION}:{_HUB}:key/foundation"
_MANAGED_KEY = f"arn:aws:kms:{_REGION}:{_HUB}:key/aws-managed-ssm"
_HUB_ROLE = f"arn:aws:iam::{_HUB}:role/openci-tf-hub-lambda-exec"
_STATE = f"arn:aws:s3:::openci-tf-state-{_HUB}"
_IAM_INLINE_LIMIT = 10_240

_CONTROL_TOKEN = "/openci-tf/clone-token/org-repo-control"
_WEBHOOK_SECRET = "/openci-tf/install/openci-tf/webhook_secret"
_MODULE_ENV = "/openci-tf/env/github/org/modules"
_CONTROLLER_SECRETS = (_CONTROL_TOKEN, _WEBHOOK_SECRET)

_BUCKETS = {
    f"{name}_bucket_{kind}": f"{prefix}openci-tf-{name}-{_HUB}"
    for name in ("tmp", "done", "package")
    for kind, prefix in (("name", ""), ("arn", "arn:aws:s3:::"))
}
_EXECUTOR = {"role_prefix": "openci-tf", "hub_lambda_exec_role_arn": _HUB_ROLE, "state_bucket_arn": _STATE}
_HUB_SETUP = {"role_prefix": "openci-tf", "state_bucket_arn": _STATE, "target_account_ids": [_HUB]}
_STATE_MACHINE = f"arn:aws:states:{_REGION}:{_HUB}:stateMachine"

# name: (module, variables, role policy resource, managed policy)
_EXECUTORS = {
    "hub-readonly": ("modules/hub-setup", _HUB_SETUP, "executor_readonly", "ReadOnlyAccess"),
    "hub-local-readonly": ("modules/hub-setup", _HUB_SETUP, "executor_local", "ReadOnlyAccess"),
    "hub-local-poweruser": (
        "modules/hub-setup", {**_HUB_SETUP, "enable_apply": True}, "executor_local", "PowerUserAccess"),
    "poweruser": ("modules/executor-poweruser", _EXECUTOR, "executor_poweruser", "PowerUserAccess"),
    "readonly-module": ("modules/executor-readonly", _EXECUTOR, "executor_readonly", "ReadOnlyAccess"),
    "legacy-remote-poweruser": (
        "modules/target-connect", {**_EXECUTOR, "enable_apply": True}, "executor_remote", "PowerUserAccess"),
}


def _mock_provider(account_id: str) -> str:
    arns = {
        "aws_dynamodb_table": f"arn:aws:dynamodb:{_REGION}:{_HUB}:table/mock",
        "aws_sqs_queue": f"arn:aws:sqs:{_REGION}:{_HUB}:mock",
        "aws_iam_role": f"arn:aws:iam::{_HUB}:role/mock",
        "aws_iam_policy": f"arn:aws:iam::{_HUB}:policy/mock",
        "aws_lambda_function": f"arn:aws:lambda:{_REGION}:{_HUB}:function:mock",
        "aws_cloudwatch_log_group": f"arn:aws:logs:{_REGION}:{_HUB}:log-group:mock",
    }
    mocks = "".join(
        f'  mock_resource "{kind}" {{\n    defaults = {{ arn = "{arn}" }}\n  }}\n' for kind, arn in arns.items()
    )
    return (
        'mock_provider "aws" {\n  override_during = plan\n'
        f'  mock_data "aws_caller_identity" {{\n    defaults = {{ account_id = "{account_id}" }}\n  }}\n'
        f'  mock_data "aws_region" {{\n    defaults = {{ name = "{_REGION}" }}\n  }}\n{mocks}}}\n'
    )


@pytest.fixture(scope="module")
def render(tmp_path_factory):
    """Return the inline role policies one module plans, by resource address."""
    root = tmp_path_factory.mktemp("controller-credential-iam")
    shutil.copytree(
        _REPO_ROOT / "infra", root / "infra", ignore=shutil.ignore_patterns(".terraform*", "tests", "*.tfvars", "backend.tf")
    )
    env = os.environ | {"AWS_EC2_METADATA_DISABLED": "true", "TF_IN_AUTOMATION": "1"}
    installed = _REPO_ROOT / "infra/modules/hub-setup/.terraform/providers"
    init_args = [f"-plugin-dir={installed}"] if installed.is_dir() else []
    cache: dict[str, dict[str, dict]] = {}

    def run(module: Path, *args: str) -> str:
        completed = subprocess.run(
            ["terraform", f"-chdir={module}", *args], capture_output=True, text=True, check=False, env=env
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        return completed.stdout

    def render_module(path: str, variables: dict, account_id: str = _HUB) -> dict[str, dict]:
        cache_key = json.dumps([path, variables, account_id], sort_keys=True)
        if cache_key in cache:
            return cache[cache_key]
        module = root / "infra" / path
        (module / "tests").mkdir(exist_ok=True)
        assignments = "".join(f"  {name} = {json.dumps(value)}\n" for name, value in variables.items())
        (module / "tests/render.tftest.hcl").write_text(
            f'{_mock_provider(account_id)}variables {{\n{assignments}}}\nrun "render" {{\n  command = plan\n}}\n',
            encoding="utf-8",
        )
        run(module, "init", "-backend=false", "-input=false", *init_args)
        events = map(json.loads, run(module, "test", "-json", "-verbose").splitlines())
        (plan,) = [event["test_plan"] for event in events if event["type"] == "test_plan"]
        cache[cache_key] = {
            change["address"]: json.loads(change["change"]["after"]["policy"])
            for change in plan["resource_changes"]
            if change["type"] == "aws_iam_role_policy" and "policy" in change["change"]["after"]
        }
        return cache[cache_key]

    return render_module


@pytest.fixture(params=sorted(_EXECUTORS))
def executor(request, render) -> tuple[dict, str]:
    path, variables, resource, managed = _EXECUTORS[request.param]
    return render(path, variables)[f"aws_iam_role_policy.{resource}"], managed


def _parameter_arn(path: str, account_id: str = _HUB) -> str:
    return f"arn:aws:ssm:{_REGION}:{account_id}:parameter{path}"


def _via_ssm(path: str, account_id: str = _HUB) -> dict[str, str]:
    return {
        "kms:ViaService": f"ssm.{_REGION}.amazonaws.com",
        "kms:EncryptionContext:PARAMETER_ARN": _parameter_arn(path, account_id),
    }


def _executor_can_call_ssm(policy: dict, action: str, resource: str) -> bool:
    """Both managed policies allow every SSM parameter read."""
    return not is_explicitly_denied(policy, action=action, resource=resource)


def _executor_can_decrypt(policy: dict, managed: str, path: str, key: str, account_id: str = _HUB) -> bool:
    """The AWS managed key trusts every SSM caller in the account; a customer key needs an IAM allow.

    ReadOnlyAccess has no kms:Decrypt. PowerUserAccess has it for every key.
    """
    if is_explicitly_denied(policy, action="kms:Decrypt", resource=key, context=_via_ssm(path, account_id)):
        return False
    return key == _MANAGED_KEY or managed == "PowerUserAccess"


def test_executors_cannot_read_or_replace_controller_parameters(executor) -> None:
    policy, _ = executor
    allowed = [
        (action, path)
        for path in (*_CONTROLLER_SECRETS, _MODULE_ENV)
        for action in (
            "ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory", "ssm:PutParameter", "ssm:DeleteParameter")
        if _executor_can_call_ssm(policy, action, _parameter_arn(path))
    ]
    assert allowed == []


def test_executors_cannot_list_controller_parameters_from_a_parent_path(executor) -> None:
    policy, _ = executor
    parents = ("/", "/openci-tf", "/openci-tf/", "/openci-tf/clone-token", "/openci-tf/install/openci-tf")
    allowed = [
        path for path in parents if _executor_can_call_ssm(policy, "ssm:GetParametersByPath", _parameter_arn(path))
    ]
    assert allowed == []


def test_executors_cannot_decrypt_controller_parameters_under_either_key(executor) -> None:
    policy, managed = executor
    allowed = [
        (path, key)
        for path in (*_CONTROLLER_SECRETS, _MODULE_ENV)
        for key in (_MANAGED_KEY, _FOUNDATION_KEY)
        if _executor_can_decrypt(policy, managed, path, key)
    ]
    assert allowed == []


def test_executors_keep_their_own_parameters_and_keys(executor) -> None:
    policy, managed = executor
    for path in ("/app/db-password", "/openci-tfx/value", "/exe-sys/sops-keys/run"):
        for action in ("ssm:GetParameter", "ssm:GetParametersByPath", "ssm:GetParameterHistory"):
            assert _executor_can_call_ssm(policy, action, _parameter_arn(path))
        assert _executor_can_decrypt(policy, managed, path, _MANAGED_KEY)
    assert _executor_can_call_ssm(policy, "ssm:DescribeParameters", f"arn:aws:ssm:{_REGION}:{_HUB}:*")
    # Workload S3, SOPS and application decrypts carry no parameter context, on any key.
    for context in ({}, {"kms:EncryptionContext:aws:s3:arn": "arn:aws:s3:::workload/key"}):
        for key in (_FOUNDATION_KEY, f"arn:aws:kms:{_REGION}:{_HUB}:key/workload"):
            assert not is_explicitly_denied(policy, action="kms:Decrypt", resource=key, context=context)


def test_executors_keep_target_state_and_locks(executor) -> None:
    policy, _ = executor
    for suffix in ("", ".tflock"):
        for action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
            assert evaluate_inline_policy(
                policy, action=action, resource=f"{_STATE}/targets/org/repo/vpc.tfstate{suffix}"
            )


@pytest.mark.parametrize("path", ["modules/executor-readonly", "modules/executor-poweruser"])
def test_remote_account_parameters_with_the_same_name_stay_with_that_account(render, path: str) -> None:
    ((_, policy),) = render(path, _EXECUTOR, _TARGET).items()
    assert _executor_can_call_ssm(policy, "ssm:GetParameter", _parameter_arn("/openci-tf/install/x/y", _TARGET))
    assert _executor_can_decrypt(policy, "PowerUserAccess", "/openci-tf/install/x/y", _MANAGED_KEY, _TARGET)


def test_executor_policies_fit_the_iam_inline_limit(executor) -> None:
    policy, _ = executor
    assert len(json.dumps(policy, separators=(",", ":"))) <= _IAM_INLINE_LIMIT


def test_session_policy_gives_back_nothing_the_role_denies(executor) -> None:
    policy, _ = executor
    session = json.loads(
        render_target_session_policy(
            account_id=_HUB, repo_name="org/repo", folder="vpc", action="apply", project_name="openci-tf"
        )
    )
    resource = _parameter_arn(_CONTROL_TOKEN)
    # A session policy only intersects with the role, so its broad allow cannot lift the role's deny.
    assert evaluate_inline_policy(session, action="ssm:GetParameter", resource=resource)
    assert is_explicitly_denied(policy, action="ssm:GetParameter", resource=resource)


_CREDENTIAL_READERS = (
    "trigger-stepf", "parse-command", "validate-and-resolve", "render-pr", "intent-create", "intent-confirm",
    "finalize-run", "run-folder-prepare-and-submit", "run-folder-apply-prepare-and-submit",
    "run-folder-destroy-prepare-and-submit",
)


@pytest.mark.parametrize("name", ["hub-local-poweruser", "poweruser"])
def test_mutation_executors_cannot_change_or_pass_the_services_that_read_credentials(render, name: str) -> None:
    path, variables, resource, _ = _EXECUTORS[name]
    policy = render(path, variables)[f"aws_iam_role_policy.{resource}"]
    for function in _CREDENTIAL_READERS:
        assert is_explicitly_denied(
            policy, action="lambda:UpdateFunctionCode",
            resource=f"arn:aws:lambda:{_REGION}:{_HUB}:function:openci-tf-{function}",
        ), function
    for role in ("lambda-role", *(n for n in _CREDENTIAL_READERS if n.endswith("prepare-and-submit"))):
        for action in ("iam:PassRole", "iam:UpdateAssumeRolePolicy"):
            assert is_explicitly_denied(
                policy, action=action, resource=f"arn:aws:iam::{_HUB}:role/openci-tf-{role}"
            ), role
    assert not is_explicitly_denied(
        policy, action="lambda:UpdateFunctionCode",
        resource=f"arn:aws:lambda:{_REGION}:{_HUB}:function:openci-tf-tracer",
    )


@pytest.fixture(scope="module")
def controller_policies(render) -> dict[str, dict]:
    """The controller's own Lambda role policies: webhook side and the three prepare lanes."""
    machines = {
        f"run_folder{lane}_state_machine_arn": f"{_STATE_MACHINE}:openci-tf-run-folder" for lane in ("", "_apply", "_destroy")
    }
    shared = {"ecr_image_uri": f"{_HUB}.dkr.ecr.{_REGION}.amazonaws.com/openci-tf@sha256:0", "kms_key_arn": _FOUNDATION_KEY}
    core = render(
        "deploy/modules/openci_tf",
        {**{k: v for k, v in _BUCKETS.items() if k != "package_bucket_arn"}, **shared, **machines},
    )
    policies = {"webhook": core["aws_iam_role_policy.lambda"], "api": core["aws_iam_role_policy.api_lambda"]}
    for lane in ("read", "apply", "destroy"):
        policies[lane] = render(
            "deploy/modules/run_folder",
            {
                **_BUCKETS, **shared, "project_name": "openci-tf", "lane": lane, "tags": {},
                "engine_init_lambda_arn": f"arn:aws:lambda:{_REGION}:{_HUB}:function:openci-tf-init-job",
                "engine_init_lambda_name": "openci-tf-init-job",
                "engine_codebuild_state_machine_arn": f"{_STATE_MACHINE}:openci-tf-codebuild",
                "engine_codebuild_project_name": "openci-tf-worker",
            },
        )["aws_iam_role_policy.prepare"]
    return policies


def _controller_reads(policy: dict, path: str) -> bool:
    return evaluate_inline_policy(
        policy, action="ssm:GetParameter", resource=_parameter_arn(path)
    ) and evaluate_inline_policy(policy, action="kms:Decrypt", resource=_FOUNDATION_KEY, context=_via_ssm(path))


def test_only_the_services_that_need_a_credential_can_decrypt_it(controller_policies) -> None:
    readers = {
        path: {name for name, policy in controller_policies.items() if _controller_reads(policy, path)}
        for path in (*_CONTROLLER_SECRETS, _MODULE_ENV, "/openci-tf/infracost/api_key")
    }
    prepare = {"read", "apply", "destroy"}
    assert readers == {
        _CONTROL_TOKEN: {"webhook", *prepare},
        _WEBHOOK_SECRET: {"webhook"},
        _MODULE_ENV: prepare,
        "/openci-tf/infracost/api_key": prepare,
    }


def test_webhook_role_decrypts_only_through_ssm_in_this_region_and_account(controller_policies) -> None:
    good = _via_ssm(_CONTROL_TOKEN)
    for context in (
        {},
        {**good, "kms:ViaService": f"secretsmanager.{_REGION}.amazonaws.com"},
        {**good, "kms:ViaService": "ssm.eu-west-1.amazonaws.com"},
        {"kms:ViaService": good["kms:ViaService"]},
        _via_ssm(_CONTROL_TOKEN, _TARGET),
    ):
        assert not evaluate_inline_policy(
            controller_policies["webhook"], action="kms:Decrypt", resource=_FOUNDATION_KEY, context=context
        )
