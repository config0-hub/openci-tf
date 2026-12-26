# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The full manifest and its digest, for one success and one failure, with fixed times."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pytest

from src.domain.engine.artifact_paths import build_folder_artifact_keys_for_run
from src.domain.engine.manifest import (
    BucketSet,
    ManifestBinding,
    build_failure_manifest,
    build_manifest,
)

RUN_ID = "1786799413753.ce05146a"
SOURCE_RUN_ID = "1786799400000.0a1b2c3d"
EXECUTION_ID = "run.0123456789ab.0"
COMMIT = "a" * 40
PIN = ("b" * 40, "c" * 40)
MODIFIED = datetime(2026, 8, 10, 12, 0, 0, tzinfo=timezone.utc)
SUBMITTED = datetime(2026, 8, 10, 11, 0, 0, tzinfo=timezone.utc)
PREFIX = f"openci-tf/org/repo/pr-17/executions/{RUN_ID}/plan/infra/vpc/"

PLAN_BODY = b"saved plan"
PLAN_SHA256 = hashlib.sha256(PLAN_BODY).hexdigest()
PLAN_METADATA = {
    "repo": "org/repo",
    "run_id": RUN_ID,
    "pinned_sha": COMMIT,
    "account_id": "123456789012",
    "folder": "infra/vpc",
    "action": "plan",
    "opentofu_runtime": "tofu:1.10.6",
    "created_at": "2026-08-10T00:00:00Z",
    "expires_at": "2026-08-11T00:00:00Z",
    "expires_after_days": 1,
    "plan_s3_uri": f"s3://tmp/{PREFIX}tf/plan.tfplan",
    "sha256_s3_uri": f"s3://tmp/{PREFIX}tf/plan.tfplan.sha256",
    "metadata_s3_uri": f"s3://tmp/{PREFIX}tf/plan-metadata.json",
    "sha256": PLAN_SHA256,
}
CHECK_ENTRY = {
    "name": "checks.json",
    "s3_uri": f"s3://tmp/{PREFIX}checks.json",
    "content_type": "application/json",
    "size": 2,
    "checksum": "d" * 64,
    "expires_at": "2026-08-11T00:00:00Z",
}
OBJECTS = {
    f"tmp/{PREFIX}init.out": (b"init\n", "text/plain"),
    f"tmp/{PREFIX}validate.out": (b"valid\n", "text/plain"),
    f"tmp/{PREFIX}tf/plan.out": (b"plan\n", "text/plain"),
    f"tmp/{PREFIX}tf/plan.tfplan": (PLAN_BODY, "application/octet-stream"),
    f"tmp/{PREFIX}tf/plan.tfplan.sha256": (f"{PLAN_SHA256}\n".encode(), "text/plain"),
    f"tmp/{PREFIX}tf/plan-metadata.json": (b"{}", "application/json"),
    f"done/{EXECUTION_ID}/done": (b"{}", "binary/octet-stream"),
    f"pkg/{EXECUTION_ID}.zip": (b"zip", "application/zip"),
}

IDENTITY = {
    "version": 1,
    "execution_id": "run.0123456789ab.0",
    "action": "plan",
    "manifest_s3_uri": f"s3://tmp/{PREFIX}manifest.json",
    "package_bucket": "pkg",
    "tmp_bucket": "tmp",
    "done_bucket": "done",
    "plan_retention_days": 1,
    "run_id": "1786799413753.ce05146a",
    "repo_name": "org/repo",
    "commit_hash": "a" * 40,
    "account_id": "123456789012",
    "folder": "infra/vpc",
    "attempt": 0,
    "source_plan_run_id": "1786799400000.0a1b2c3d",
    "pr_number": 17,
    "pointer_type": "plan",
    "rules_commit": "b" * 40,
    "rules_tree": "c" * 40,
}
SUCCESS = {
    **IDENTITY,
    "generated_at": "2026-08-10T12:00:00Z",
    "pipeline_plan_focus": True,
    "entries": [
        {
            "name": "init.out",
            "s3_uri": f"s3://tmp/{PREFIX}init.out",
            "content_type": "text/plain",
            "size": 5,
            "checksum": "06111c6797d5e5932b792d0c3afdf13bc912ba44af806058bbca4770d8915305",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        {
            "name": "validate.out",
            "s3_uri": f"s3://tmp/{PREFIX}validate.out",
            "content_type": "text/plain",
            "size": 6,
            "checksum": "009d962905920ad0e3ff46c6987fad36418982deb81796fd1f58e326d167c268",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        {
            "name": "tf/plan.out",
            "s3_uri": f"s3://tmp/{PREFIX}tf/plan.out",
            "content_type": "text/plain",
            "size": 5,
            "checksum": "1b4025dc7b8d27cf38df85e77b20ed44a00851a2c28b338560560d85deded8e3",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        {
            "name": "done",
            "s3_uri": "s3://done/run.0123456789ab.0/done",
            "content_type": "binary/octet-stream",
            "size": 2,
            "checksum": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
            "expires_at": "2027-08-10T00:00:00Z",
        },
        {
            "name": "package",
            "s3_uri": "s3://pkg/run.0123456789ab.0.zip",
            "content_type": "application/zip",
            "size": 3,
            "checksum": "4a70fe9aa6436e02c2dea340fbd1e352e4ef2d8ce6ca52ad25d4b95471fc8bf2",
            "expires_at": "2026-09-09T00:00:00Z",
        },
        {
            "name": "plan.tfplan",
            "s3_uri": f"s3://tmp/{PREFIX}tf/plan.tfplan",
            "content_type": "application/octet-stream",
            "size": 10,
            "checksum": "a76be30b27364201c033014b5ecc81ec0e4fc94d350ef1c4b3e6985df033f47c",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        {
            "name": "plan.tfplan.sha256",
            "s3_uri": f"s3://tmp/{PREFIX}tf/plan.tfplan.sha256",
            "content_type": "text/plain",
            "size": 65,
            "checksum": "f3a25083c2cd868bd0902b15a7df165b194252adbb2ffdf9a18efee992761029",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        {
            "name": "plan-metadata.json",
            "s3_uri": f"s3://tmp/{PREFIX}tf/plan-metadata.json",
            "content_type": "application/json",
            "size": 2,
            "checksum": "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
            "expires_at": "2026-08-11T00:00:00Z",
        },
        CHECK_ENTRY,
    ],
    "manifest_sha256": "134e6854c774eff0c7f66533242bf64d0fad03e749d0e8118539eac8def706d2",
}
FAILURE = {
    **IDENTITY,
    "generated_at": "2026-08-10T11:00:00Z",
    "failure_reason": "tofu plan failed",
    "entries": [CHECK_ENTRY],
}


@pytest.fixture(autouse=True)
def _default_retention(monkeypatch):
    for name in (
        "PLAN_RETENTION_DAYS",
        "TMP_LIFECYCLE_DAYS",
        "PACKAGE_LIFECYCLE_DAYS",
        "DONE_LIFECYCLE_DAYS",
    ):
        monkeypatch.delenv(name, raising=False)


def _head(bucket, key):
    stored = OBJECTS.get(f"{bucket}/{key}")
    if stored is None:
        return None
    body, content_type = stored
    return {"content_length": len(body), "content_type": content_type, "last_modified": MODIFIED}


def _read(bucket, key, _max_bytes):
    return OBJECTS[f"{bucket}/{key}"][0]


def _collected(*, failure_reason=None, head_object=_head):
    """The manifest Collect builds for a checked, focused PR plan."""
    return build_manifest(
        execution_id=EXECUTION_ID,
        buckets=BucketSet(
            tmp_bucket="tmp",
            done_bucket="done",
            package_bucket="pkg",
            done_uri=f"s3://done/{EXECUTION_ID}/done",
            package_uri=f"s3://pkg/{EXECUTION_ID}.zip",
        ),
        binding=ManifestBinding(
            run_id=RUN_ID,
            repo_name="org/repo",
            commit_hash=COMMIT,
            account_id="123456789012",
            folder="infra/vpc",
            attempt=0,
            source_plan_run_id=SOURCE_RUN_ID,
            pr_number=17,
            pointer_type="plan",
        ),
        action="plan",
        head_object=head_object,
        read_object_bytes=_read,
        plan_metadata=PLAN_METADATA,
        plan_dimensions={
            "repo_name": "org/repo",
            "commit_hash": COMMIT,
            "account_id": "123456789012",
            "folder": "infra/vpc",
            "run_id": RUN_ID,
        },
        failure_reason=failure_reason,
        generated_at_source=SUBMITTED,
        folder_keys=build_folder_artifact_keys_for_run(
            repo_name="org/repo",
            run_id=RUN_ID,
            folder_path="infra/vpc",
            pr_number=17,
            pointer_type="plan",
        ),
        manifest_object_key=f"{PREFIX}manifest.json",
        pipeline_plan_focus=True,
        pin=PIN,
        check_entry=dict(CHECK_ENTRY),
    )


def _failed_before_collect():
    return build_failure_manifest(
        execution_id=EXECUTION_ID,
        tmp_bucket="tmp",
        done_bucket="done",
        package_bucket="pkg",
        action="plan",
        failure_reason="tofu plan failed",
        run_id=RUN_ID,
        repo_name="org/repo",
        commit_hash=COMMIT,
        account_id="123456789012",
        folder="infra/vpc",
        attempt=0,
        generated_at_source=SUBMITTED,
        source_plan_run_id=SOURCE_RUN_ID,
        pr_number=17,
        pointer_type="plan",
        pin=PIN,
        check_entry=dict(CHECK_ENTRY),
    )


def test_success_manifest_json_and_digest():
    assert _collected() == SUCCESS


# Two builders write a failure. Only the one Collect calls records the focus flag.
@pytest.mark.parametrize(
    ("build", "own_fields"),
    [
        pytest.param(
            _failed_before_collect,
            {"manifest_sha256": "cf8924adeb6f35b04e06101e64027dea0a39e1e5b77d09ecf3937179ae003f0f"},
            id="build_failure_manifest",
        ),
        pytest.param(
            lambda: _collected(failure_reason="tofu plan failed", head_object=lambda *_: None),
            {
                "pipeline_plan_focus": True,
                "manifest_sha256": "bb48aebae19b3fea5ea8e46862e1272e65f59a604d5a7d1b59cc7496d2bff640",
            },
            id="build_manifest",
        ),
    ],
)
def test_failure_manifest_json_and_digest(build, own_fields):
    assert build() == {**FAILURE, **own_fields}
