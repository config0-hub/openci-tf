# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The progress of an apply or destroy, with only the table calls that the deployed role may make."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.artifact_limits import MAX_INNER_STATE_BYTES, STEP_FUNCTIONS_STATE_LIMIT
from src.domain.engine.inner_state import serialized_state_bytes
from src.domain.run.limits import MAX_FOLDER_PATH_LENGTH, MAX_FOLDERS_PER_REQUEST
from src.platform.aws import run_registry
from src.platform.aws.run_registry.keys import folder_submission_sk, folder_summary_sk, run_meta_sk, run_pk
from src.services.run_folder import notify, publish_mutation_progress
from tests.helpers.asl_reachability import render_mutation_outer_definition
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition

_RUN = "1787000000000.abc12345"
_ACCOUNT = "123456789012"
_BUILD = "openci-tf-worker:11111111-2222-3333-4444-555555555555"
_FOLDERS = ["infra/a", "infra/b"]
_FUTURE = 4_000_000_000


def _granted() -> set[str]:
    """Return the registry actions that Terraform gives to the role of the Lambda that posts the progress."""
    source = (Path(__file__).parents[2] / "infra/deploy/modules/run_folder/iam.tf").read_text(encoding="utf-8")
    policy = source.split('resource "aws_iam_role_policy" "prepare" {', 1)[1].split("\n}", 1)[0]
    [statement] = [line for line in policy.splitlines() if "-run-registry" in line and '"Allow"' in line]
    return set(re.findall(r'"dynamodb:(\w+)"', statement))


class _Table:
    """The run registry under that role. A call that the role may not make fails as it does in AWS."""

    def __init__(self) -> None:
        self.granted = _granted()
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[str] = []

    def put(self, sk: str, **fields: Any) -> None:
        self.rows[run_pk(_RUN), sk] = {"pk": run_pk(_RUN), "sk": sk, "expire_ttl": _FUTURE, **fields}

    def __getattr__(self, name: str) -> Callable[..., dict[str, Any]]:
        action = "".join(part.title() for part in name.split("_"))

        def call(**request: Any) -> dict[str, Any]:
            self.calls.append(action)
            if action not in self.granted:
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": f"dynamodb:{action}"}}, action)
            key = request["Key"]["pk"], request["Key"]["sk"]
            if action == "GetItem":
                return {"Item": self.rows[key]} if key in self.rows else {}
            assert action == "UpdateItem" and key in self.rows
            self.rows[key]["notification_status"] = request["ExpressionAttributeValues"][":notification_status"]
            return {}

        return call


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    table = _Table()
    monkeypatch.setattr(run_registry._shared, "_table", lambda: table)
    for name, value in {
        "RUN_REGISTRY_TABLE_NAME": "registry", "AWS_REGION": "us-east-1", "ENGINE_CODEBUILD_PROJECT_NAME": "openci-tf-worker",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(publish_mutation_progress, "get_github_token", lambda _path: "sample-token")
    table.put(
        run_meta_sk(), notification_target={"type": "github_pr", "pr_number": PR_NUMBER},
        sfn_execution_arn=f"arn:aws:states:us-east-1:{_ACCOUNT}:execution:openci-tf-apply:{_RUN}",
    )
    table.put(folder_submission_sk("infra/b", 0), status="accepted", execution_id="exec-b")
    return table


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    return FakeGitHub(monkeypatch, pat="sample-token")


def _submit_second(action: str, **fields: Any) -> dict[str, object]:
    """Folder 2 of 2 was accepted by CodeBuild. Report it as the submit Lambda does."""
    event = {
        "run_id": _RUN, "repo_name": REPO, "folder": "infra/b", "action": action, "commit_hash": HEAD_SHA,
        "account_id": _ACCOUNT, "ssm_openci_tf_github_token": "/sample/token", "run_folders": _FOLDERS,
        "command_context": {"comment_body": f"tf {action} confirm <redacted>", "folder_number": 2, "folder_count": 2},
        **fields,
    }
    result: dict[str, object] = {"exec_id": "exec-b", "attempt": 0, "codebuild_build_id": _BUILD}
    return notify._notify_after_acceptance(event=event, lane_mode=action, result=result)


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(
    ("row", "shown"),
    [
        ({"status": "succeeded", "succeeded": True}, "- ✅ `infra/a`: "),
        ({"status": "failed", "succeeded": False}, "- ❌ `infra/a`: "),
        (None, "- ❔ `infra/a`: "),
        ({"status": "succeeded", "succeeded": True, "expire_ttl": 1}, "- ❔ `infra/a`: "),
    ],
    ids=["succeeded", "failed", "gone", "expired"],
)
def test_the_deployed_role_can_post_the_job_and_the_earlier_results(
    table: _Table, github: FakeGitHub, action: str, row: dict[str, Any] | None, shown: str
) -> None:
    if row is not None:
        table.put(folder_summary_sk("infra/a"), folder="infra/a", account_id=_ACCOUNT, **row)

    assert _submit_second(action) == {"notification_status": "succeeded"}

    [body] = github.bodies("pat-owner")
    assert shown in body and "`infra/b` in account" in body
    assert "CodeBuild job" in body and "11111111-2222-3333-4444-555555555555" in body
    assert set(table.calls) <= table.granted and "Query" not in table.granted
    assert table.rows[run_pk(_RUN), folder_submission_sk("infra/b", 0)]["notification_status"] == "succeeded"


@pytest.mark.parametrize(
    "fields",
    [{"run_folders": None}, {"run_folders": ["infra/b"]}, {"run_folders": ["infra/b", "infra/a"]}, {"run_folders": "infra/a"}],
    ids=["started_before_upgrade", "too_short", "other_order", "no_list"],
)
def test_a_folder_list_that_does_not_fit_gives_the_link_and_no_guess(
    table: _Table, github: FakeGitHub, fields: dict[str, Any]
) -> None:
    table.put(folder_summary_sk("infra/a"), folder="infra/a", status="succeeded", succeeded=True)

    assert _submit_second("apply", **fields) == {"notification_status": "succeeded"}

    [body] = github.bodies("pat-owner")
    assert "CodeBuild job" in body and "`infra/a`" not in body and "✅" not in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_the_state_machines_pass_the_folder_list_to_that_lambda(action: str) -> None:
    outer = render_mutation_outer_definition(f"openci_tf_{action}")
    assert outer["States"]["RunFoldersSequential"]["ItemSelector"]["run_folders.$"] == "$.folders"
    # Every state between the list and the Lambda passes its whole input on.
    folder_states = outer["States"]["RunFoldersSequential"]["Iterator"]["States"]
    assert folder_states["SequentialRunFolder"]["Parameters"]["Input.$"] == "$"
    submit = load_rendered_run_folder_definition(action)["States"]["PrepareAndSubmit"]
    assert not {"Parameters", "InputPath"} & set(submit)


def test_the_largest_folder_list_fits_the_reserve_of_the_folder_state() -> None:
    """The list joins a folder after its size was checked, so it may only use the reserve of that check."""
    largest = ["x" * MAX_FOLDER_PATH_LENGTH] * MAX_FOLDERS_PER_REQUEST
    assert serialized_state_bytes({"run_folders": largest}) < (STEP_FUNCTIONS_STATE_LIMIT - MAX_INNER_STATE_BYTES) // 2


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_resolve_step_that_failed_is_never_tried_again(action: str) -> None:
    """The console says that such a run changed nothing. A second try could still start a folder."""
    assert "Retry" not in render_mutation_outer_definition(f"openci_tf_{action}")["States"]["ValidateAndResolve"]
