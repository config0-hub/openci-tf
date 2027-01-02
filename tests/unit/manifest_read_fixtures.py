# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fake registry and S3 for manifest and plan read tests."""
from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from src.domain.engine.artifact_limits import MAX_BINARY_PLAN_BYTES
from src.domain.engine.manifest import BucketSet, ManifestBinding, _canonical_manifest_digest, build_manifest
from src.domain.engine.run_artifact_layout import resolve_run_artifact_layout
from src.domain.run.folder_id import encode_folder_id
from src.platform.aws import s3
from tests.unit.manifest_fixtures import committed_success_plan_manifest, complete_plan_object_mocks

_NOW = datetime(2099, 1, 1, tzinfo=timezone.utc)
_LATER = "2099-01-02T00:00:00Z"
_TMP, _DONE, _PACKAGES = "tmp-bucket", "done-bucket", "package-bucket"
_RUN_ID = "1800000000500.782994e3"
_FOLDER = "infra/a"
_EXECUTION_ID = f"{_RUN_ID}.d6f1589f8762.0"
_COMMIT = "a" * 40
_CALLER = "arn:aws:iam::123456789012:role/ci"
_UNAVAILABLE = "Artifact unavailable. It may have expired or storage access was denied."

_BODIES = {
    "init.out": b"Initializing",
    "tfsec.json": b'{"results": []}',
    "plan.tfplan": b"binary plan",
    "done": b'{"steps": []}',
}

_Change = Callable[["_World"], None]


class _World:
    """One finished plan run: its registry rows, its objects and one caller."""

    def __init__(self) -> None:
        self.now = _NOW
        self.caller: str | None = _CALLER
        self.policy: dict[str, Any] = {
            "trigger_ids": ["trigger-1"],
            "actions": ["plan"],
            "artifact_classes": ["manifest", "text", "json"],
            "binary_plan": True,
        }
        self.run_param = _RUN_ID
        self.folder_param = encode_folder_id(_FOLDER)
        self.run: dict[str, Any] | None = {
            "run_id": _RUN_ID,
            "trigger_id": "trigger-1",
            "repo_name": "org/repo",
            "commit_hash": _COMMIT,
            "action": "plan",
            "expire_ttl": 9_999_999_999,
        }
        self.folder: dict[str, Any] | None = {
            "folder": _FOLDER,
            "account_id": "123456789012",
            "execution_id": _EXECUTION_ID,
            "attempt": 0,
            "expire_ttl": 9_999_999_999,
        }
        self.folder_reads_left: int | None = None
        self.manifest = committed_success_plan_manifest(
            execution_id=_EXECUTION_ID,
            tmp_bucket=_TMP,
            done_bucket=_DONE,
            package_bucket=_PACKAGES,
            run_id=_RUN_ID,
            commit_hash=_COMMIT,
            folder=_FOLDER,
        )
        self.objects: dict[str, tuple[str | None, bytes]] = {}
        self.requests: list[str] = []
        self.gone: set[str] = set()
        self.grown: set[str] = set()
        self.denied: set[str] = set()
        for entry in self.manifest["entries"]:
            entry["expires_at"] = _LATER
            if entry["name"] in _BODIES:
                self.put(entry["name"], _BODIES[entry["name"]])
        self.sign()
        self.folder["manifest_s3_uri"] = self.manifest["manifest_s3_uri"]

    def entry(self, name: str) -> dict[str, Any]:
        return next(row for row in self.manifest["entries"] if row["name"] == name)

    def put(self, name: str, body: bytes) -> None:
        entry = self.entry(name)
        entry["size"] = len(body)
        entry["checksum"] = hashlib.sha256(body).hexdigest()
        self.objects[entry["s3_uri"]] = (entry["content_type"], body)

    def swap(self, name: str, *, body: bytes | None = None, content_type: str | None = None) -> None:
        uri = self.entry(name)["s3_uri"]
        old_type, old_body = self.objects[uri]
        self.objects[uri] = (content_type or old_type, old_body if body is None else body)

    def sign(self) -> None:
        self.manifest["manifest_sha256"] = _canonical_manifest_digest(self.manifest)
        assert self.folder is not None
        self.folder["manifest_sha256"] = self.manifest["manifest_sha256"]
        self.objects[self.manifest["manifest_s3_uri"]] = (
            "application/json",
            json.dumps(self.manifest).encode("utf-8"),
        )

    def resource(self, service: str, **_kwargs: Any) -> "_World":
        assert service == "dynamodb"
        return self

    def Table(self, name: str) -> "_World":
        assert name == "registry"
        return self

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        if Key["pk"] != f"run#{_RUN_ID}":
            return {}
        if Key["sk"] == "meta":
            return {"Item": self.run} if self.run else {}
        if self.folder is None or self.folder_reads_left == 0:
            return {}
        if self.folder_reads_left is not None:
            self.folder_reads_left -= 1
        return {"Item": self.folder}

    def _answer(self, method: str, bucket: str, key: str) -> tuple[dict[str, Any], bytes]:
        uri = f"s3://{bucket}/{key}"
        request = "manifest"
        if uri != self.manifest["manifest_s3_uri"]:
            self.requests.append(method)
            request = f"{method} {self.requests.count(method)}"
        if request in self.denied:
            operation = "GetObject" if method == "GET" else "HeadObject"
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "private detail"}}, operation)
        if request in self.gone or uri not in self.objects:
            code = "404" if method == "HEAD" else "NoSuchKey"
            raise ClientError({"Error": {"Code": code, "Message": "missing"}}, method)
        content_type, body = self.objects[uri]
        length = MAX_BINARY_PLAN_BYTES + 1 if request in self.grown else len(body)
        answer: dict[str, Any] = {"ContentLength": length, "LastModified": _NOW, "content_length": length}
        if content_type is not None:
            answer["ContentType"] = content_type
            answer["content_type"] = content_type
        return answer, body

    def head_object(self, *, Bucket: str, Key: str, **_kwargs: Any) -> dict[str, Any]:
        return self._answer("HEAD", Bucket, Key)[0]

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        answer, body = self._answer("GET", Bucket, Key)
        return {**answer, "Body": io.BytesIO(body)}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    fake = _World()
    monkeypatch.setattr(boto3, "resource", fake.resource)
    monkeypatch.setattr(s3, "s3_client", lambda: fake)
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("TMP_BUCKET_NAME", _TMP)
    monkeypatch.setenv("DONE_BUCKET_NAME", _DONE)
    return fake


def _run(**fields: Any) -> _Change:
    return lambda world: world.run.update(fields)  # type: ignore[union-attr]


def _folder(**fields: Any) -> _Change:
    return lambda world: world.folder.update(fields)  # type: ignore[union-attr]


def _entry(name: str, **fields: Any) -> _Change:
    def change(world: _World) -> None:
        world.entry(name).update(fields)
        world.sign()

    return change


def _publish_pr(world: _World, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    _run(action=action, notification_target={"type": "github_pr", "pr_number": 17})(world)
    world.policy["actions"] = [action]
    monkeypatch.setenv("TMP_BUCKET_NAME", _TMP)
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _: world.run)
    layout = resolve_run_artifact_layout(
        repo_name="org/repo", run_id=_RUN_ID, folder_path=_FOLDER, action=action,
    )
    dimensions = dict(
        repo_name="org/repo", run_id=_RUN_ID, commit_hash=_COMMIT,
        folder=_FOLDER, account_id="123456789012", attempt=0,
    )
    binding = ManifestBinding(**dimensions, pr_number=layout.pr_number, pointer_type=layout.pointer_type)
    metadata, head, read = complete_plan_object_mocks(
        **dimensions, execution_id=_EXECUTION_ID, last_modified=_NOW,
        pr_number=layout.pr_number, pointer_type=layout.pointer_type,
    )
    metadata["action"] = action
    world.manifest = build_manifest(
        execution_id=_EXECUTION_ID, action=action, binding=binding,
        buckets=BucketSet("tmp", _DONE, _PACKAGES, f"s3://{_DONE}/{_EXECUTION_ID}/done",
                          f"s3://{_PACKAGES}/{_EXECUTION_ID}.zip"),
        head_object=head, read_object_bytes=read, folder_keys=layout.folder_keys,
        manifest_object_key=layout.folder_keys.manifest_json,
        plan_metadata=None if action == "drift" else metadata, plan_dimensions=dimensions,
    )
    world.objects.clear()
    world.put("init.out", _BODIES["init.out"])
    world.put("drift.json" if action == "drift" else "tfsec.json", b'{"results":[]}')
    if action != "drift":
        world.put("plan.tfplan", b"x")
        world.entry("plan.tfplan")["expires_at"] = _LATER
    world.sign()
    _folder(manifest_s3_uri=world.manifest["manifest_s3_uri"])(world)