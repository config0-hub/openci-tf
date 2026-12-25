# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every answer of the manifest route and the artifact route."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from src.domain.engine.manifest import _canonical_manifest_digest
from src.domain.run.folder_id import encode_folder_id
from src.services.api import artifact_access, handler as api
from tests.unit.manifest_fixtures import committed_success_plan_manifest

_NOW = datetime(2099, 1, 1, tzinfo=timezone.utc)
_LATER = "2099-01-02T00:00:00Z"
_TMP, _DONE, _PACKAGES = "tmp-bucket", "done-bucket", "package-bucket"
_RUN_ID = "1800000000500.782994e3"
_FOLDER = "infra/a"
_EXECUTION_ID = f"{_RUN_ID}.d6f1589f8762.0"
_COMMIT = "a" * 40
_CALLER = "arn:aws:iam::123456789012:role/ci"

_BODIES = {
    "init.out": b"Initializing",
    "tfsec.json": b'{"results": []}',
    "plan.tfplan": b"binary plan",
    "done": b'{"steps": []}',
}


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
        self.objects: dict[str, tuple[str, bytes]] = {}
        # S3 functions that find no artifact, find one that grew too large since
        # the call before, or are refused by AWS.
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
        """Store one artifact and make its manifest entry describe it."""
        entry = self.entry(name)
        entry["size"] = len(body)
        entry["checksum"] = hashlib.sha256(body).hexdigest()
        self.objects[entry["s3_uri"]] = (entry["content_type"], body)

    def swap(self, name: str, *, body: bytes | None = None, content_type: str | None = None) -> None:
        """Change the stored object behind the back of the manifest."""
        uri = self.entry(name)["s3_uri"]
        old_type, old_body = self.objects[uri]
        self.objects[uri] = (content_type or old_type, old_body if body is None else body)

    def sign(self) -> None:
        """Store the manifest with a valid digest that the folder row knows."""
        self.manifest["manifest_sha256"] = _canonical_manifest_digest(self.manifest)
        assert self.folder is not None
        self.folder["manifest_sha256"] = self.manifest["manifest_sha256"]
        self.objects[self.manifest["manifest_s3_uri"]] = (
            "application/json",
            json.dumps(self.manifest).encode("utf-8"),
        )

    # The registry table.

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

    # The S3 functions that the handler imports.

    def _read(self, function: str, bucket: str, key: str) -> tuple[str, bytes] | None:
        uri = f"s3://{bucket}/{key}"
        if uri != self.manifest["manifest_s3_uri"]:
            if function in self.denied:
                raise ClientError(
                    {"Error": {"Code": "AccessDenied", "Message": "denied"}}, function
                )
            if function in self.gone:
                return None
        return self.objects.get(uri)

    def head_object(self, bucket: str, key: str) -> dict[str, Any] | None:
        found = self._read("head_object", bucket, key)
        if found is None:
            return None
        return {"content_length": len(found[1]), "content_type": found[0]}

    def get_object_bytes(self, bucket: str, key: str, max_bytes: int) -> bytes | None:
        found = self._read("get_object_bytes", bucket, key)
        if found is None:
            return None
        if len(found[1]) > max_bytes or "get_object_bytes" in self.grown:
            raise ValueError(f"object exceeds {max_bytes} bytes")
        return found[1]

    def get_bounded_json(self, bucket: str, key: str, max_bytes: int) -> dict[str, Any] | None:
        found = self._read("get_bounded_json", bucket, key)
        if found is None:
            return None
        if len(found[1]) > max_bytes:
            raise ValueError(f"JSON sidecar exceeds {max_bytes} bytes")
        payload = json.loads(found[1])
        if not isinstance(payload, dict):
            raise TypeError("JSON sidecar must be an object")
        return payload

    def get_bounded_text(
        self, bucket: str, key: str, max_bytes: int, allowed: frozenset[str]
    ) -> tuple[str, str] | None:
        found = self._read("get_bounded_text", bucket, key)
        if found is None:
            return None
        if len(found[1]) > max_bytes:
            raise ValueError(f"artifact exceeds {max_bytes} bytes")
        if found[0] not in allowed:
            raise ValueError("artifact content type is not allowed")
        return found[0], found[1].decode("utf-8")

    def presign_get(self, bucket: str, key: str, expires_in: int) -> str:
        return f"https://signed.example/{bucket}/{key}?ttl={expires_in}"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    fake = _World()

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fake.now

    monkeypatch.setattr(artifact_access, "datetime", _Clock)
    monkeypatch.setattr(boto3, "resource", fake.resource)
    for name in (
        "get_bounded_json",
        "get_bounded_text",
        "get_object_bytes",
        "head_object",
        "presign_get",
    ):
        monkeypatch.setattr(api, name, getattr(fake, name))
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("TMP_BUCKET_NAME", _TMP)
    monkeypatch.setenv("DONE_BUCKET_NAME", _DONE)
    return fake


def _call(
    world: _World, monkeypatch: pytest.MonkeyPatch, route: str, name: str | None = None
) -> tuple[int, Any]:
    monkeypatch.setenv("API_CALLER_POLICY_JSON", json.dumps({_CALLER: world.policy}))
    iam = {} if world.caller is None else {"userArn": world.caller}
    event = {
        "requestContext": {
            "routeKey": f"GET /runs/{{run_id}}/folders/{{folder}}/{route}",
            "authorizer": {"iam": iam},
        },
        "pathParameters": {"run_id": world.run_param, "folder": world.folder_param},
        "queryStringParameters": None if name is None else {"name": name},
    }
    response = api.handler(event, object())
    return response["statusCode"], json.loads(response["body"])


_Change = Callable[[_World], None]


def _set(attribute: str, value: Any) -> _Change:
    return lambda world: setattr(world, attribute, value)


def _run(**fields: Any) -> _Change:
    return lambda world: world.run.update(fields)  # type: ignore[union-attr]


def _folder(**fields: Any) -> _Change:
    return lambda world: world.folder.update(fields)  # type: ignore[union-attr]


def _policy(**fields: Any) -> _Change:
    return lambda world: world.policy.update(fields)


def _manifest(**fields: Any) -> _Change:
    def change(world: _World) -> None:
        world.manifest.update(fields)
        world.sign()

    return change


def _manifest_body(body: bytes | None) -> _Change:
    def change(world: _World) -> None:
        uri = world.manifest["manifest_s3_uri"]
        if body is None:
            del world.objects[uri]
        else:
            world.objects[uri] = ("application/json", body)

    return change


def _entry(name: str, **fields: Any) -> _Change:
    def change(world: _World) -> None:
        world.entry(name).update(fields)
        world.sign()

    return change


def _artifact(name: str, body: bytes) -> _Change:
    def change(world: _World) -> None:
        world.put(name, body)
        world.sign()

    return change


def _same(_world: _World) -> None:
    return None


_OVER_ARTIFACT_LIMIT = 262_145
_OVER_MANIFEST_LIMIT = b'{"a": "' + b"x" * 65_536 + b'"}'

# Answers that both routes give before they read the manifest.
_SHARED_REFUSALS = [
    (_set("run", None), 404, "run not found or expired"),
    (_run(expire_ttl=1), 404, "run not found or expired"),
    (_set("caller", None), 403, "missing verified caller identity"),
    (
        _set("caller", "arn:aws:iam::123456789012:role/other"),
        403,
        "caller arn:aws:iam::123456789012:role/other is not authorized for the API",
    ),
    (_run(trigger_id="trigger-2"), 403, "caller is not authorized for this repository"),
    (_run(action="report"), 403, "caller is not authorized for this action"),
    (_set("folder_param", "not*an*id"), 400, "invalid folder_id"),
    (_set("folder", None), 400, "folder execution not found or expired"),
    (_folder(expire_ttl=1), 400, "folder execution not found or expired"),
    # The row goes away between the two reads that a request makes.
    (_set("folder_reads_left", 1), 404, "folder execution not found or expired"),
    (_folder(execution_id=None), 404, "manifest not available"),
]

_MANIFEST_REFUSALS = [
    (_set("run_param", "bad id"), 400, "invalid run_id"),
    *_SHARED_REFUSALS,
    (_policy(artifact_classes=["text"]), 403, "caller is not authorized for this artifact class"),
    (_folder(manifest_s3_uri=None), 404, "manifest not available"),
    (_folder(manifest_s3_uri="s3://tmp-bucket/other.json"), 404, "manifest not available"),
    (_manifest_body(None), 404, "manifest object missing"),
    (_manifest_body(b"{}"), 404, "manifest invalid"),
    (_manifest(version=2), 404, "manifest invalid"),
    (_manifest(commit_hash="b" * 40), 404, "manifest invalid"),
    (_folder(manifest_sha256="0" * 64), 404, "manifest digest mismatch"),
    (_folder(manifest_sha256=None), 404, "manifest digest mismatch"),
]

# Errors that the handler does not catch. API Gateway turns each into a 500.
_MANIFEST_ERRORS = [
    (_manifest_body(_OVER_MANIFEST_LIMIT), ValueError, "JSON sidecar exceeds 65536 bytes"),
    (_manifest_body(b"{"), json.JSONDecodeError, "Expecting property name"),
    (_manifest_body(b"[]"), TypeError, "JSON sidecar must be an object"),
]


@pytest.mark.parametrize(
    ("change", "status", "text"), [(_same, 200, None), *_MANIFEST_REFUSALS]
)
def test_manifest_route_answers(
    monkeypatch: pytest.MonkeyPatch,
    world: _World,
    change: _Change,
    status: int,
    text: str | None,
) -> None:
    change(world)
    body = world.manifest if text is None else {"error": text}
    assert _call(world, monkeypatch, "manifest") == (status, body)


@pytest.mark.parametrize(("change", "error", "text"), _MANIFEST_ERRORS)
def test_manifest_route_errors_that_end_in_a_500(
    monkeypatch: pytest.MonkeyPatch,
    world: _World,
    change: _Change,
    error: type[Exception],
    text: str,
) -> None:
    change(world)
    with pytest.raises(error, match=text):
        _call(world, monkeypatch, "manifest")


_ARTIFACT_ANSWERS = [
    ("init.out", _same, {"content_type": "text/plain", "body": "Initializing"}),
    (
        "init.out",
        _artifact("init.out", b"x" * 65_536),
        {"content_type": "text/plain", "body": "x" * 65_536},
    ),
    ("tfsec.json", _same, {"results": []}),
    ("done", _same, {"content_type": "binary/octet-stream", "body": '{"steps": []}'}),
    (
        "plan.tfplan",
        _same,
        {
            "download_url": (
                "https://signed.example/tmp-bucket/"
                f"openci-tf/org/repo/{_RUN_ID}/{_FOLDER}/tf/plan.tfplan?ttl=900"
            ),
            "expires_in": 900,
            "content_type": "application/octet-stream",
        },
    ),
    # The link never outlives the object.
    (
        "plan.tfplan",
        _set("now", _NOW + timedelta(days=1, seconds=-60)),
        {
            "download_url": (
                "https://signed.example/tmp-bucket/"
                f"openci-tf/org/repo/{_RUN_ID}/{_FOLDER}/tf/plan.tfplan?ttl=60"
            ),
            "expires_in": 60,
            "content_type": "application/octet-stream",
        },
    ),
]

_NAME_ERROR = "invalid run_id, folder, or artifact name"
_ARTIFACT_REFUSALS = [
    ("init.out", _set("run_param", "bad id"), 400, _NAME_ERROR),
    ("", _same, 400, _NAME_ERROR),
    ("other.txt", _same, 400, _NAME_ERROR),
    ("tf/plan.out", _same, 400, _NAME_ERROR),
    *[("init.out", *row) for row in _SHARED_REFUSALS],
    ("init.out", _manifest_body(None), 404, "manifest missing"),
    ("init.out", _manifest_body(b"{}"), 404, "manifest missing"),
    ("init.out", _manifest(version=2), 404, "manifest invalid"),
    ("init.out", _manifest(commit_hash="b" * 40), 404, "manifest invalid"),
    ("init.out", _folder(manifest_sha256="0" * 64), 404, "manifest digest mismatch"),
    ("init.out", _folder(manifest_sha256=None), 404, "manifest digest mismatch"),
    # The manifest of a plan without a cost table has no such entry.
    ("infracost.output", _same, 404, "artifact not in manifest"),
    ("package", _same, 404, "artifact not available"),
    ("init.out", _entry("init.out", expires_at="2098-12-31T00:00:00Z"), 410, "artifact expired"),
    ("plan.tfplan", _entry("plan.tfplan", expires_at="2098-12-31T00:00:00Z"), 410, "artifact expired"),
    # Less than one second left: not expired yet, but no link can be signed.
    (
        "plan.tfplan",
        _set("now", _NOW + timedelta(days=1, milliseconds=-500)),
        410,
        "artifact expired",
    ),
    # Text artifacts.
    (
        "init.out",
        _policy(artifact_classes=["json"]),
        403,
        "caller is not authorized for this artifact class",
    ),
    (
        "init.out",
        _entry("init.out", content_type="text/plain; charset=utf-8"),
        403,
        "artifact type not exposed via inline read",
    ),
    ("init.out", _set("gone", {"get_bounded_text"}), 404, "artifact missing"),
    ("init.out", _set("gone", {"head_object"}), 404, "artifact missing"),
    ("init.out", _set("gone", {"get_object_bytes"}), 404, "artifact missing"),
    ("init.out", lambda w: w.swap("init.out", body=b"short"), 404, "artifact metadata mismatch"),
    (
        "init.out",
        lambda w: w.swap("init.out", content_type="application/json"),
        404,
        "artifact metadata mismatch",
    ),
    ("init.out", lambda w: w.swap("init.out", body=b"INITIALIZING"), 404, "artifact checksum mismatch"),
    ("init.out", _artifact("init.out", b"x" * 65_537), 413, "artifact exceeds inline bound"),
    # JSON artifacts.
    (
        "tfsec.json",
        _policy(artifact_classes=["text"]),
        403,
        "caller is not authorized for this artifact class",
    ),
    ("tfsec.json", _set("gone", {"get_bounded_json"}), 404, "artifact missing"),
    ("tfsec.json", _set("gone", {"head_object"}), 404, "artifact missing"),
    ("tfsec.json", _set("gone", {"get_object_bytes"}), 404, "artifact missing"),
    ("tfsec.json", lambda w: w.swap("tfsec.json", body=b"{}"), 404, "artifact metadata mismatch"),
    (
        "tfsec.json",
        lambda w: w.swap("tfsec.json", content_type="text/plain"),
        404,
        "artifact metadata mismatch",
    ),
    (
        "tfsec.json",
        lambda w: w.swap("tfsec.json", body=b'{"RESULTS": []}'),
        404,
        "artifact checksum mismatch",
    ),
    # The binary plan.
    (
        "plan.tfplan",
        _policy(binary_plan=False),
        403,
        "caller is not authorized for binary plan download",
    ),
    ("plan.tfplan", _set("gone", {"head_object"}), 404, "artifact missing"),
    ("plan.tfplan", _set("gone", {"get_object_bytes"}), 404, "artifact missing"),
    ("plan.tfplan", lambda w: w.swap("plan.tfplan", body=b"short"), 404, "artifact metadata mismatch"),
    (
        "plan.tfplan",
        lambda w: w.swap("plan.tfplan", content_type="text/plain"),
        404,
        "artifact metadata mismatch",
    ),
    (
        "plan.tfplan",
        lambda w: w.swap("plan.tfplan", body=b"BINARY PLAN"),
        404,
        "artifact checksum mismatch",
    ),
    # Here, and only here, a reader's ValueError is an answer and not a 500.
    ("plan.tfplan", _set("grown", {"get_object_bytes"}), 400, "invalid artifact uri"),
]


# Errors that the handler does not catch. API Gateway turns each into a 500.
_ARTIFACT_ERRORS = [
    ("init.out", _manifest_body(_OVER_MANIFEST_LIMIT), ValueError, "JSON sidecar exceeds 65536 bytes"),
    ("init.out", _manifest_body(b"{"), json.JSONDecodeError, "Expecting property name"),
    ("init.out", _manifest_body(b"[]"), TypeError, "JSON sidecar must be an object"),
    (
        "init.out",
        lambda w: w.swap("init.out", body=b"x" * _OVER_ARTIFACT_LIMIT),
        ValueError,
        "artifact exceeds 262144 bytes",
    ),
    (
        "init.out",
        lambda w: w.swap("init.out", content_type="text/html"),
        ValueError,
        "artifact content type is not allowed",
    ),
    (
        "tfsec.json",
        lambda w: w.swap("tfsec.json", body=b"x" * _OVER_ARTIFACT_LIMIT),
        ValueError,
        "JSON sidecar exceeds 262144 bytes",
    ),
    ("tfsec.json", lambda w: w.swap("tfsec.json", body=b"{"), json.JSONDecodeError, "Expecting property name"),
    ("tfsec.json", lambda w: w.swap("tfsec.json", body=b"[]"), TypeError, "JSON sidecar must be an object"),
    ("init.out", _set("grown", {"get_object_bytes"}), ValueError, "object exceeds 262144 bytes"),
    ("tfsec.json", _set("grown", {"get_object_bytes"}), ValueError, "object exceeds 262144 bytes"),
    ("plan.tfplan", _set("denied", {"head_object"}), ClientError, "AccessDenied"),
    ("plan.tfplan", _set("denied", {"get_object_bytes"}), ClientError, "AccessDenied"),
]


@pytest.mark.parametrize(
    ("name", "change", "status", "body"),
    [
        *[(name, change, 200, body) for name, change, body in _ARTIFACT_ANSWERS],
        *[
            (name, change, status, {"error": text})
            for name, change, status, text in _ARTIFACT_REFUSALS
        ],
    ],
)
def test_artifact_route_answers(
    monkeypatch: pytest.MonkeyPatch,
    world: _World,
    name: str,
    change: _Change,
    status: int,
    body: dict[str, Any],
) -> None:
    change(world)
    assert _call(world, monkeypatch, "artifacts", name) == (status, body)


@pytest.mark.parametrize(("name", "change", "error", "text"), _ARTIFACT_ERRORS)
def test_artifact_route_errors_that_end_in_a_500(
    monkeypatch: pytest.MonkeyPatch,
    world: _World,
    name: str,
    change: _Change,
    error: type[Exception],
    text: str,
) -> None:
    change(world)
    with pytest.raises(error, match=text):
        _call(world, monkeypatch, "artifacts", name)
