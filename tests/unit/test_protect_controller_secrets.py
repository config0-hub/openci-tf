# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Moving stored controller credentials to the foundation key, against a stub aws."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "alias/openci-tf-foundation"
_TOKEN = "/openci-tf/clone-token/org-repo-control"
_SECRET = "/openci-tf/install/openci-tf/webhook_secret"
_OTHER = "/openci-tf/clone-token/another-install"

_STUB_AWS = """#!{python}
import json, pathlib, sys

args = sys.argv[1:]
file = pathlib.Path(__file__).with_name("aws.json")
state = json.loads(file.read_text())
command = " ".join(args[:2])
state["calls"].append(args)

def option(name):
    return args[args.index(name) + 1]

def fail(error, message=""):
    file.write_text(json.dumps(state))
    sys.exit(f"An error occurred ({{error}}) when calling the {{command}} operation: {{message}}")

if command in state["fail"]:
    fail(state["fail"][command])
result = {{}}
if command == "kms describe-key":
    result = {{"KeyMetadata": {{"KeyId": "1234", "Arn": "arn:aws:kms:us-east-1:111111111111:key/1234"}}}}
elif command == "iam get-role-policy":
    role, policy = option("--role-name"), option("--policy-name")
    if role not in state["roles"]:
        fail("NoSuchEntity", f"The role with name {{role}} cannot be found.")
    if policy != state["policy_names"].get(role, f"{{role}}-policy"):
        fail("NoSuchEntity", f"The role policy with name {{policy}} cannot be found.")
    result = {{"PolicyDocument": {{"Statement": [{{"Sid": state["roles"][role]}}]}}}}
elif command == "dynamodb query":
    result = {{"Items": state["rows"]}}
elif command == "ssm describe-parameters":
    name = option("--parameter-filters").split("Values=")[1]
    found = state["parameters"].get(name)
    result = {{"Parameters": [{{"Name": name, "Type": found["Type"], "KeyId": found["KeyId"], "Tier": found["Tier"]}}] if found else []}}
elif command == "ssm get-parameter":
    name = option("--name")
    found = state["parameters"][name]
    result = {{"Parameter": {{"Name": name, "Value": found["Value"], "Version": found["Version"]}}}}
    found["Version"] += state["concurrent_writes"]
elif command == "ssm put-parameter":
    path = pathlib.Path(option("--cli-input-json").removeprefix("file://"))
    assert path.stat().st_mode & 0o077 == 0 and path.parent.stat().st_mode & 0o077 == 0
    request = json.loads(path.read_text())
    assert request["Overwrite"] is True
    found = state["parameters"][request["Name"]]
    found.update({{key: request[key] for key in ("Value", "KeyId", "Tier", "Type")}})
    found["Version"] += 1
    result = {{"Version": found["Version"]}}
else:
    fail("UnexpectedCall")
file.write_text(json.dumps(state))
print(json.dumps(result))
"""


def _parameter(value: str, key: str = "alias/aws/ssm", **values: object) -> dict:
    return {"Value": value, "KeyId": key, "Type": "SecureString", "Tier": "Standard", "Version": 3, **values}


def _row(**values: str) -> dict:
    return {name: {"S": value} for name, value in values.items()}


@pytest.fixture
def account(tmp_path: Path):
    aws = tmp_path / "aws"
    aws.write_text(_STUB_AWS.format(python=sys.executable))
    aws.chmod(0o755)
    state = {
        "calls": [], "fail": {}, "concurrent_writes": 0,
        "roles": {
            "openci-tf-lambda-role": "DecryptControllerParameters",
            "openci-tf-executor-readonly": "DenyControllerParameterDecrypt",
            "openci-tf-executor-poweruser": "DenyControllerParameterDecrypt",
        },
        "policy_names": {"openci-tf-lambda-role": "openci-tf-lambda-policy"},
        "rows": [
            _row(webhook_secret_ssm=_SECRET, ssm_openci_tf_github_token=_TOKEN),
            _row(webhook_secret_ssm=_SECRET, ssm_openci_tf_github_token=_TOKEN),
        ],
        "parameters": {
            _TOKEN: _parameter('{"private_key":"-----BEGIN\\nPRIVATE \\"é\\"\\n"}\n', Tier="Advanced"),
            _SECRET: _parameter("hmac-secret"),
            _OTHER: _parameter("not-ours"),
        },
    }

    def run(**changes: object) -> tuple[subprocess.CompletedProcess[str], dict]:
        state.update(changes)
        (tmp_path / "aws.json").write_text(json.dumps(state))
        completed = subprocess.run(
            [_REPO_ROOT / "scripts/protect_controller_secrets.sh"],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "OPENCI_TF_PROJECT": "openci-tf"},
            capture_output=True, text=True, check=False,
        )
        state.update(json.loads((tmp_path / "aws.json").read_text()))
        return completed, state

    run.state = state
    return run


def _writes(state: dict) -> int:
    return sum(call[:2] == ["ssm", "put-parameter"] for call in state["calls"])


def test_moves_registered_credentials_once_and_keeps_their_values(account) -> None:
    before = {name: dict(value) for name, value in account.state["parameters"].items()}
    completed, state = account()
    assert completed.returncode == 0, completed.stderr
    for name in (_TOKEN, _SECRET):
        assert state["parameters"][name] == {**before[name], "KeyId": _KEY, "Version": 4}
    assert state["parameters"][_OTHER] == before[_OTHER]
    for secret in ("PRIVATE", "hmac-secret"):
        assert secret not in completed.stdout + completed.stderr + json.dumps(state["calls"])

    again, state = account()
    assert again.returncode == 0 and again.stdout.count("already protected") == 2
    assert _writes(state) == 2


@pytest.mark.parametrize("key", ["1234", "arn:aws:kms:us-east-1:111111111111:key/1234"])
def test_the_key_id_and_arn_count_as_the_foundation_key(account, key: str) -> None:
    completed, state = account(parameters={_TOKEN: _parameter("a", key), _SECRET: _parameter("b", key)})
    assert completed.returncode == 0 and _writes(state) == 0


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"roles": {"openci-tf-lambda-role": "old"}}, "Deploy this release first"),
        ({"roles": {"openci-tf-lambda-role": "DecryptControllerParameters", "openci-tf-executor-poweruser": "old"}},
         "openci-tf-executor-poweruser predates"),
        ({"fail": {"kms describe-key": "NotFoundException"}}, "install the foundation"),
        ({"fail": {"kms describe-key": "AccessDeniedException"}}, "could not look up"),
        ({"policy_names": {}}, "could not read the policy of openci-tf-lambda-role"),
        ({"policy_names": {"openci-tf-lambda-role": "openci-tf-lambda-policy", "openci-tf-executor-poweruser": "renamed"}},
         "could not read the policy of openci-tf-executor-poweruser"),
        ({"fail": {"iam get-role-policy": "AccessDenied"}}, "could not read the policy"),
        ({"rows": [_row(webhook_secret_ssm="/acme/secret", ssm_openci_tf_github_token=_TOKEN)]}, "outside the controller's paths"),
        ({"parameters": {_TOKEN: _parameter("a", Type="String")}}, "not a SecureString"),
        ({"parameters": {}}, "does not exist"),
    ],
)
def test_refuses_before_any_write(account, change: dict, message: str) -> None:
    completed, state = account(**change)
    assert completed.returncode != 0
    assert message in completed.stderr
    assert _writes(state) == 0


def test_reports_a_credential_that_changed_during_the_move(account) -> None:
    completed, _ = account(concurrent_writes=1)
    assert completed.returncode != 0
    assert "changed while it was being moved" in completed.stderr
