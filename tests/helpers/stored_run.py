# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Store the files of a folder run in an in-memory S3, with the manifest that Collect would write."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.engine.artifact_paths import expected_destroy_plan_artifact_uris, expected_plan_artifact_uris
from src.domain.engine.manifest import BucketSet, ManifestBinding, build_manifest
from src.domain.engine.run_artifact_layout import build_run_artifact_layout
from src.platform.aws import s3
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO

ACCOUNT = "123456789012"
PLAN_TEXT = {"plan": "tf/plan.out", "report": "tf/plan.out", "drift": "tf/plan.out", "plan_destroy": "destroy.plan.out",
             "apply": "plan-show.out", "destroy": "plan-show.out"}
_SCANS = {
    "tfsec.json": '{"results":[]}', "tfsec.output": "No problems detected!",
    "infracost.json": '{"totalMonthlyCost":"0"}', "infracost.output": "",
}


class FakeS3:
    """Answer the S3 calls that the product makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        monkeypatch.setattr(s3, "s3_client", lambda: self)

    def store(self, bucket: str, key: str, body: bytes, content_type: str) -> None:
        self.objects[bucket, key] = {"body": body, "type": content_type, "modified": datetime.now(timezone.utc)}

    def _stored(self, bucket: str, key: str) -> dict[str, Any]:
        if (bucket, key) not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "GetObject")
        return self.objects[bucket, key]

    def head_object(self, *, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        stored = self._stored(Bucket, Key)
        return {"ContentLength": len(stored["body"]), "ContentType": stored["type"], "LastModified": stored["modified"],
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(stored["body"]).digest()).decode()}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        stored = self._stored(Bucket, Key)
        return {"ContentLength": len(stored["body"]), "ContentType": stored["type"], "LastModified": stored["modified"],
                "Body": io.BytesIO(stored["body"])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, **condition: Any) -> dict[str, Any]:
        if condition.get("IfNoneMatch") and (Bucket, Key) in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.store(Bucket, Key, Body, ContentType)
        return {}

    def list_objects_v2(self, *, Bucket: str, Prefix: str, **_: Any) -> dict[str, Any]:
        return {"Contents": [
            {"Key": key, "Size": len(stored["body"])}
            for (bucket, key), stored in sorted(self.objects.items()) if bucket == Bucket and key.startswith(Prefix)
        ]}


def _plan_metadata(action: str, layout: Any, run_id: str, folder: str, plan: bytes) -> dict[str, Any]:
    find = expected_destroy_plan_artifact_uris if action == "plan_destroy" else expected_plan_artifact_uris
    uris = find(bucket="tmp", repo_name=REPO, run_id=run_id, folder_path=folder,
                pr_number=layout.pr_number, pointer_type=layout.pointer_type)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    return {
        "repo": REPO, "run_id": run_id, "pinned_sha": HEAD_SHA, "account_id": ACCOUNT, "folder": folder, "action": action,
        "opentofu_runtime": "tofu:1.10.6", "created_at": now.strftime(stamp),
        "expires_at": (now + timedelta(days=1)).strftime(stamp), "expires_after_days": 1,
        "plan_s3_uri": uris.plan, "sha256_s3_uri": uris.checksum, "metadata_s3_uri": uris.metadata,
        "sha256": hashlib.sha256(plan).hexdigest(),
    }


class StoredRun:
    """One folder attempt: its files, its manifest and the outcome that Collect returns."""

    def __init__(
        self, bucket: FakeS3, action: str, run_id: str, folder: str, texts: dict[str, str],
        *, error: str | None = None, source_run_id: str | None = None, attempt: int = 0,
    ) -> None:
        self.bucket, self.action, self.folder = bucket, action, folder
        layout = build_run_artifact_layout(
            repo_name=REPO, run_id=run_id, folder_path=folder, action=action, pr_number=PR_NUMBER
        )
        self.prefix = layout.folder_keys.prefix
        self.execution_id = f"{run_id}.{folder.replace('/', '-')}.{attempt}"
        files = {"init.out": "Terraform has been successfully initialized!", "validate.out": "Success!"}
        if action in {"plan", "report"}:
            files |= _SCANS
        if action == "drift":
            files["drift.json"] = '{"drift": true}'
        for name, text in {**files, **texts}.items():
            self.write(name, text)
        bucket.store("done", f"{self.execution_id}/done", b"{}", "binary/octet-stream")
        bucket.store("packages", f"{self.execution_id}.zip", b"zip", "application/zip")
        metadata = None
        if action in {"plan", "report", "plan_destroy"} and error is None:
            plan = f"binary plan of {folder}".encode()
            metadata = _plan_metadata(action, layout, run_id, folder, plan)
            for uri, body, kind in (
                (metadata["plan_s3_uri"], plan, "application/octet-stream"),
                (metadata["sha256_s3_uri"], metadata["sha256"].encode(), "text/plain"),
                (metadata["metadata_s3_uri"], json.dumps(metadata).encode(), "application/json"),
            ):
                bucket.store("tmp", uri.removeprefix("s3://tmp/"), body, kind)
        self.manifest = build_manifest(
            execution_id=self.execution_id,
            buckets=BucketSet("tmp", "done", "packages", f"s3://done/{self.execution_id}/done",
                              f"s3://packages/{self.execution_id}.zip"),
            binding=ManifestBinding(
                run_id=run_id, repo_name=REPO, commit_hash=HEAD_SHA, account_id=ACCOUNT, folder=folder, attempt=attempt,
                source_plan_run_id=source_run_id, pr_number=layout.pr_number, pointer_type=layout.pointer_type,
            ),
            action=action, head_object=s3.head_object, read_object_bytes=s3.get_object_bytes, plan_metadata=metadata,
            plan_dimensions={"repo_name": REPO, "commit_hash": HEAD_SHA, "account_id": ACCOUNT, "folder": folder, "run_id": run_id},
            failure_reason=error, folder_keys=layout.folder_keys, manifest_object_key=layout.folder_keys.manifest_json,
        )
        self.write("manifest.json", json.dumps(self.manifest))
        self.outcome: dict[str, Any] = {
            "folder": folder, "account_id": ACCOUNT, "execution_id": "outer.child",
            "output": {
                "exec_id": self.execution_id, "succeeded": error is None, "attempt": attempt,
                "pointers": {"plan_metadata": metadata["metadata_s3_uri"]} if metadata else {},
                "manifest_s3_uri": self.manifest["manifest_s3_uri"],
                "manifest_sha256": self.manifest["manifest_sha256"],
                **({"error": error} if error else {}),
            },
        }

    def write(self, name: str, text: str) -> None:
        kind = "application/json" if name.endswith(".json") else "text/plain"
        self.bucket.store("tmp", f"{self.prefix}{name}", text.encode(), kind)

    def remove(self, name: str) -> None:
        del self.bucket.objects["tmp", f"{self.prefix}{name}"]

    def row(self, **fields: Any) -> dict[str, Any]:
        """Return the registry row that Collect stores for this attempt."""
        return {
            "folder": self.folder, "account_id": ACCOUNT, "execution_id": self.execution_id, "attempt": self.outcome["output"]["attempt"],
            "status": "succeeded" if self.outcome["output"]["succeeded"] else "failed",
            "manifest_s3_uri": self.manifest["manifest_s3_uri"], "manifest_sha256": self.manifest["manifest_sha256"],
            **fields,
        }
