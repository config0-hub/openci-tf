# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What one PR render reads from S3, and how often."""

from __future__ import annotations

import time
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.artifact_paths import artifact_names, build_folder_artifact_keys_for_run
from src.domain.formatters.artifacts import (
    PRINTED_ARTIFACTS,
    folder_comment,
    pipeline_plan_preview_comment,
    summary,
)
from src.platform.aws import s3
from src.services.render import artifact_access
from src.services.render import handler as render

_FOLDER = "infra/a"
_RUN_ID = "1787000000000.abc12345"
_SOURCE_RUN_ID = "1786000000000.7e34ddd6"

# What a run of ``tf plan`` leaves under the folder prefix.
_PLAN_ARTIFACTS = {
    "init.out": "Terraform has been successfully initialized!",
    "validate.out": "Success! The configuration is valid.",
    "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy",
    "drift.json": '{"drift":true}',
    "tfsec.json": '{"results":[]}',
    "tfsec.output": "No problems detected!",
    "infracost.json": '{"totalMonthlyCost":"12.50"}',
    "infracost.output": "OVERALL TOTAL $12.50",
    "tf/plan.tfplan": "binary plan",
    "tf/plan.tfplan.sha256": "0" * 64,
    "tf/plan-metadata.json": "{}",
    "manifest.json": "{}",
}
_ALL_ARTIFACTS = {
    **_PLAN_ARTIFACTS,
    "checks.json": "{}",
    "destroy.plan.out": "Plan: 0 to add, 0 to change, 1 to destroy",
    "plan-show.out": "Plan: 1 to add, 0 to change, 0 to destroy",
    "apply.out": "Apply complete!",
    "destroy.out": "Destroy complete!",
}


def _render_event(action: str, output: dict[str, Any], **webhook: Any) -> dict[str, Any]:
    return {
        "action": action,
        "run_id": _RUN_ID,
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": "a" * 40,
            **webhook,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
        "outcomes": [
            {
                "folder": _FOLDER,
                "account_id": "123456789012",
                "execution_id": "outer.child",
                "output": {"exec_id": "inner.0", "succeeded": True, **output},
            }
        ],
        "skipped": [],
    }


def _posted_comments(monkeypatch) -> list[str]:
    """Let a render run without AWS or GitHub. Returns the list its comments go to."""
    posted: list[str] = []
    github = SimpleNamespace(
        create_comment=lambda _repo, _pr, body: posted.append(body) or len(posted)
    )
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render, "GitHubClient", lambda _: github)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    return posted


@pytest.mark.parametrize(
    ("webhook", "manifest", "plan_text_reads"),
    [
        pytest.param({}, {"source_plan_run_id": _SOURCE_RUN_ID}, 1, id="one-folder"),
        pytest.param({}, {}, 0, id="manifest-names-no-source-plan"),
        pytest.param(
            {"pipeline": "core", "pipeline_step_index": 1, "pipeline_step_count": 2},
            {"source_plan_run_id": _SOURCE_RUN_ID},
            0,
            id="pipeline-step",
        ),
    ],
)
def test_one_source_plan_read_per_applied_folder(monkeypatch, webhook, manifest, plan_text_reads):
    posted = _posted_comments(monkeypatch)
    manifests_read: list[str] = []
    plan_texts_read: list[str] = []
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {})
    monkeypatch.setattr(
        render, "get_bounded_json", lambda _bucket, key, _max: manifests_read.append(key) or manifest
    )
    # The source plan has no text, so the renderer looks for it under each key it knows.
    monkeypatch.setattr(
        artifact_access, "get_object_bytes", lambda _bucket, key, _max: plan_texts_read.append(key)
    )

    render.handler(
        _render_event("apply", {"manifest_s3_uri": "s3://tmp/run/manifest.json"}, **webhook), None
    )

    assert manifests_read == ["run/manifest.json"]
    assert len(plan_texts_read) == plan_text_reads
    assert len(posted) == 1
    assert (_SOURCE_RUN_ID in posted[0]) is bool(manifest)


class _RecordedArtifacts(dict[str, str]):
    """The artifacts of one folder. Notes each name whose text a formatter reads."""

    def __init__(self, read: set[str]) -> None:
        super().__init__(_ALL_ARTIFACTS)
        self._read = read

    def get(self, name: str, default: Any = None) -> Any:
        self._read.add(name)
        return super().get(name, default)

    def __getitem__(self, name: str) -> str:
        self._read.add(name)
        return super().__getitem__(name)

    def values(self) -> Any:
        raise AssertionError("a formatter reads the text of every artifact")

    def items(self) -> Any:
        raise AssertionError("a formatter reads the text of every artifact")


def test_formatters_read_only_the_listed_artifacts(monkeypatch):
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    read: set[str] = set()
    artifacts = _RecordedArtifacts(read)
    folder = {"folder": _FOLDER, "account_id": "123456789012"}
    succeeded = {**folder, "succeeded": True}
    failed = {**folder, "succeeded": False, "status": "failed", "error": "exit 1"}
    outcomes = [
        succeeded,
        failed,
        {**folder, "status": "infrastructure_error", "error": "no build"},
        {**folder, "status": "in_progress"},
        {**folder, "credential_expired": True},
    ]

    for action in ("plan", "plan_destroy", "report"):
        for outcome in outcomes:
            folder_comment(_FOLDER, outcome, artifacts, action=action)
            summary([outcome], {_FOLDER: artifacts}, action=action)
    for action in ("plan", "plan_destroy"):
        pipeline_plan_preview_comment(
            [succeeded], {_FOLDER: artifacts}, action=action, steps=[[_FOLDER]]
        )
    for action in ("apply", "destroy"):
        for outcome in (succeeded, failed):
            render._mutation_folder_comment(
                _FOLDER,
                outcome,
                artifacts,
                action=action,
                commit_hash="a" * 40,
                console_url=None,
                run_id=_RUN_ID,
                repo_name="org/repo",
                pr_number=7,
                source_plan_run_id=None,
            )
            render._checkpoint_row_from_outcome(
                step_index=1, step_count=1, action=action, outcome=outcome, artifacts=artifacts
            )
            summary([outcome], {_FOLDER: artifacts}, action=action)

    assert read == PRINTED_ARTIFACTS


def test_artifact_downloads_per_planned_folder(monkeypatch):
    prefix = build_folder_artifact_keys_for_run(
        repo_name="org/repo",
        run_id=_RUN_ID,
        folder_path=_FOLDER,
        pr_number=7,
        pointer_type="plan",
    ).prefix
    assert set(artifact_names("plan")) < set(_PLAN_ARTIFACTS)
    downloads: list[str] = []

    class S3:
        def list_objects_v2(self, **request: Any) -> dict[str, Any]:
            assert request["Prefix"] == prefix
            return {
                "Contents": [
                    {"Key": f"{prefix}{name}", "Size": len(text)}
                    for name, text in _PLAN_ARTIFACTS.items()
                ]
            }

        def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
            name = Key.removeprefix(prefix)
            downloads.append(name)
            return {"ContentType": "text/plain", "Body": BytesIO(_PLAN_ARTIFACTS[name].encode())}

    posted = _posted_comments(monkeypatch)
    monkeypatch.setattr(s3.boto3, "client", lambda *_, **__: S3())
    # Not counted here: one GET that checks the plan metadata, by its own key and limit.
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)

    render.handler(_render_event("plan", {}), None)

    assert sorted(downloads) == sorted(PRINTED_ARTIFACTS.intersection(_PLAN_ARTIFACTS))
    assert len(downloads) == 7
    assert len(posted) == 1
    # A name that is listed and not downloaded still gets its link.
    for name in ("manifest.json", "plan.tfplan", "plan.tfplan.sha256", "plan-metadata.json"):
        assert f"[{name}](" in posted[0]


class _EarlierIsSlower:
    """An S3 prefix of small text objects. The first one listed takes the longest to download."""

    def __init__(self, names: list[str], *, missing: frozenset[str] = frozenset()) -> None:
        self._names = names
        self._missing = missing

    def list_objects_v2(self, **_: Any) -> dict[str, Any]:
        return {"Contents": [{"Key": f"run/{name}", "Size": 2} for name in self._names]}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        name = Key.removeprefix("run/")
        time.sleep(0.05 * (len(self._names) - self._names.index(name) - 1))
        if name in self._missing:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": name}}, "GetObject")
        return {"ContentType": "text/plain", "Body": BytesIO(name.encode())}


def test_artifacts_come_back_in_listing_order(monkeypatch):
    bucket = _EarlierIsSlower(["init.out", "manifest.json", "tf/plan.out", "validate.out"])
    monkeypatch.setattr(s3.boto3, "client", lambda *_, **__: bucket)

    artifacts = s3.list_text_prefix(
        "tmp", "run/", 100, frozenset({"text/plain"}), PRINTED_ARTIFACTS
    )

    assert list(artifacts.items()) == [
        ("init.out", "init.out"),
        ("manifest.json", ""),
        ("tf/plan.out", "tf/plan.out"),
        ("validate.out", "validate.out"),
    ]


def test_first_failed_download_in_listing_order_is_raised(monkeypatch):
    bucket = _EarlierIsSlower(
        ["init.out", "tf/plan.out", "validate.out"],
        missing=frozenset({"tf/plan.out", "validate.out"}),
    )
    monkeypatch.setattr(s3.boto3, "client", lambda *_, **__: bucket)

    with pytest.raises(ClientError, match="tf/plan.out"):
        s3.list_text_prefix("tmp", "run/", 100, frozenset({"text/plain"}), PRINTED_ARTIFACTS)
