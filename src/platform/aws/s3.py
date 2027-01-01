# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""S3 helpers for openci-tf."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

_MANIFEST_CONFLICT_MAX_BYTES = 65_536

# One retry policy for every S3 call. A freshly created bucket answers 503
# SlowDown while S3 scales the prefix; botocore standard mode retries it with
# full-jitter exponential backoff (rand * min(2 ** n, 20) seconds). Twelve total
# attempts wait about 75 s on average, and at most about 150 s.
_S3_RETRY_CONFIG = Config(retries={"mode": "standard", "total_max_attempts": 12})

_SHA256_HEX = __import__("re").compile(r"^[0-9a-f]{64}$")

_ARTIFACT_CONTENT_TYPES: dict[str, str] = {
    "init.out": "text/plain",
    "validate.out": "text/plain",
    "plan.out": "text/plain",
    "apply.out": "text/plain",
    "plan-show.out": "text/plain",
    "destroy.out": "text/plain",
    "destroy.plan.out": "text/plain",
    "destroy.plan.tfplan": "application/octet-stream",
    "destroy.plan.tfplan.sha256": "text/plain",
    "destroy-plan-metadata.json": "application/json",
    "drift.json": "application/json",
    "checks.json": "application/json",
    "tfsec.json": "application/json",
    "tfsec.output": "text/plain",
    "infracost.json": "application/json",
    "infracost.output": "text/plain",
    "plan.tfplan": "application/octet-stream",
    "plan.tfplan.sha256": "text/plain",
    "plan-metadata.json": "application/json",
    "manifest.json": "application/json",
}


# Stands in for a text whose bytes the run's manifest does not vouch for.
UNVERIFIED_TEXT = "[artifact rejected: not verified by the run manifest]"


class ObjectTooLargeError(ValueError):
    """The object is longer than the reader allows."""


def _content_type_for_key(key: str) -> str:
    name = key.rsplit("/", 1)[-1]
    if name in _ARTIFACT_CONTENT_TYPES:
        return _ARTIFACT_CONTENT_TYPES[name]
    if name.endswith(".zip"):
        return "application/zip"
    return "application/octet-stream"


def _decode_checksum_sha256(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if _SHA256_HEX.fullmatch(value):
        return value
    try:
        decoded = base64.b64decode(value)
        if len(decoded) == 32:
            return decoded.hex()
    except (ValueError, TypeError):
        return None
    return None


@lru_cache(maxsize=1)
def s3_client():
    """Return an S3 client that retries throttling with the shared policy."""
    return boto3.client("s3", config=_S3_RETRY_CONFIG)


def head_object(bucket: str, key: str) -> dict[str, Any] | None:
    """Check if an S3 object exists. Returns metadata dict or None."""
    client = s3_client()
    try:
        resp = client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        return {
            "content_length": resp["ContentLength"],
            "last_modified": resp["LastModified"],
            "version_id": resp.get("VersionId"),
            "content_type": resp.get("ContentType", "application/octet-stream"),
            "etag": resp.get("ETag", ""),
            "checksum_sha256": _decode_checksum_sha256(resp.get("ChecksumSHA256")),
        }
    except ClientError as e:
        if e.response["Error"]["Code"] == "404":
            return None
        raise


# Presigned URLs use the regional virtual host (<bucket>.s3.<region>.amazonaws.com).
# The global host answers 307 TemporaryRedirect for a bucket younger than about
# a day, and a presigned request cannot follow that redirect.
_PRESIGN_CONFIG = Config(
    signature_version="s3v4",
    s3={"addressing_style": "virtual", "us_east_1_regional_endpoint": "regional"},
)


@lru_cache(maxsize=1)
def _presign_client():
    return boto3.client("s3", config=_PRESIGN_CONFIG)


def presign_get(bucket: str, key: str, expires_in: int) -> str:
    return _presign_client().generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expires_in)


def presign_put(bucket: str, key: str, expires_in: int, *, content_type: str | None = None) -> str:
    ctype = content_type or _content_type_for_key(key)
    return _presign_client().generate_presigned_url(
        "put_object",
        Params={"Bucket": bucket, "Key": key, "ContentType": ctype},
        ExpiresIn=expires_in,
    )


def upload_file(path: str, bucket: str, key: str, *, content_type: str | None = None) -> None:
    """Upload a local file. With ``content_type``, in one PUT that stores the file's SHA-256.

    ``client.upload_file`` cannot store it: it sends a large file in parts, and S3
    then keeps a checksum of the part checksums, not of the file.
    """
    client = s3_client()
    if content_type:
        with open(path, "rb") as body:
            digest = hashlib.file_digest(body, "sha256").digest()
            body.seek(0)
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=body,
                ContentType=content_type,
                ChecksumSHA256=base64.b64encode(digest).decode("ascii"),
            )
    else:
        client.upload_file(path, bucket, key)


def put_text(*, bucket: str, key: str, body: bytes, if_match: str | None = None) -> None:
    """Write a text object. With ``if_match``, only over the version with that ETag."""
    params: dict[str, Any] = {
        "Bucket": bucket,
        "Key": key,
        "Body": body,
        "ContentType": "text/plain",
    }
    if if_match is not None:
        params["IfMatch"] = if_match
    s3_client().put_object(**params)


def _media_type(content_type: str | None) -> str:
    return (content_type or "application/octet-stream").split(";", 1)[0]


def read_bounded(
    bucket: str,
    key: str,
    max_bytes: int,
    *,
    label: str,
    allowed_content_types: frozenset[str] | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    """Read one object of at most ``max_bytes``. Returns (body, meta) or None if absent.

    The size and the content type are checked before the body is read. ``label``
    names the kind of object in the size error.
    """
    too_large = f"{label} exceeds {max_bytes} bytes"
    if label != "artifact":  # that error has never named its object
        too_large += f": s3://{bucket}/{key}"
    client = s3_client()
    try:
        response = client.get_object(Bucket=bucket, Key=key)
        content_length = int(response["ContentLength"])
        content_type = response.get("ContentType")
        stream = response["Body"]
        try:
            if content_length > max_bytes:
                raise ObjectTooLargeError(too_large)
            if allowed_content_types is not None and _media_type(content_type) not in allowed_content_types:
                raise ValueError(f"{label} content type is not allowed")
            body = stream.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ObjectTooLargeError(too_large)
        except ValueError:
            stream.close()
            raise
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey"}:
            return None
        raise
    return body, {
        "version_id": response.get("VersionId"),
        "last_modified": response.get("LastModified"),
        "content_type": content_type,
        "content_length": content_length,
    }


def get_object_bytes(bucket: str, key: str, max_bytes: int) -> bytes | None:
    """Read bounded object bytes. Returns None when the object is absent."""
    stored = read_bounded(bucket, key, max_bytes, label="object")
    return None if stored is None else stored[0]


def put_json_create_only(bucket: str, key: str, payload: dict[str, Any]) -> str:
    """Upload a JSON object only when the key is absent."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    client = s3_client()
    try:
        response = client.put_object(
            Bucket=bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            IfNoneMatch="*",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "PreconditionFailed":
            raise
        existing = get_bounded_json(bucket, key, _MANIFEST_CONFLICT_MAX_BYTES)
        if existing != payload:
            raise ValueError(f"manifest already exists with different content: s3://{bucket}/{key}") from error
        head = head_object(bucket, key)
        return str((head or {}).get("version_id") or "")
    return str(response.get("VersionId") or "")


def get_bounded_json_with_meta(
    bucket: str,
    key: str,
    max_bytes: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Download bounded JSON from S3 with object metadata. Returns (payload, meta).

    The done-marker probe reads through here and looks for expired credentials in
    the error text. A failed HEAD has no error body and a failed GET has one, so
    without the HEAD the probe would take another route.
    """
    client = s3_client()
    try:
        head = client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
    except ClientError as error:
        if error.response["Error"]["Code"] in {"404", "NoSuchKey"}:
            return None, None
        raise
    content_length = int(head["ContentLength"])
    if content_length > max_bytes:
        raise ObjectTooLargeError(f"JSON object exceeds {max_bytes} bytes: s3://{bucket}/{key}")
    stored = read_bounded(bucket, key, max_bytes, label="JSON object")
    if stored is None:
        return None, None
    body, meta = stored
    if len(body) > content_length:
        raise ValueError(f"JSON object exceeds declared content length: s3://{bucket}/{key}")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"malformed JSON object: s3://{bucket}/{key}") from error
    if not isinstance(payload, dict):
        raise TypeError("JSON object must be an object")
    return payload, {
        **meta,
        "content_type": meta["content_type"] or "application/json",
        "content_length": content_length,
    }


def get_bounded_json(bucket: str, key: str, max_bytes: int) -> dict[str, Any] | None:
    """Download a bounded JSON sidecar. Returns None if absent."""
    stored = read_bounded(bucket, key, max_bytes, label="JSON sidecar")
    if stored is None:
        return None
    payload = json.loads(stored[0].decode("utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("JSON sidecar must be an object")
    return payload


def get_bounded_text(bucket: str, key: str, max_bytes: int, allowed_content_types: frozenset[str]) -> tuple[str, str] | None:
    """Fetch exactly one bounded text object. Returns (content_type, body) or None."""
    stored = read_bounded(
        bucket, key, max_bytes, label="artifact", allowed_content_types=allowed_content_types
    )
    if stored is None:
        return None
    body, meta = stored
    return _media_type(meta["content_type"]), body.decode("utf-8", errors="replace")


def list_execution_prefixes(bucket: str, prefix: str, *, max_scan: int) -> tuple[str, ...]:
    """List immediate execution IDs only. A partial history cannot authorize a plan."""
    client = s3_client()
    params = {"Bucket": bucket, "Prefix": prefix, "Delimiter": "/", "MaxKeys": max_scan + 1}
    ids: list[str] = []
    for _ in range(max_scan):
        page = client.list_objects_v2(**params)
        for item in page.get("CommonPrefixes", []):
            path = item["Prefix"]
            if not path.startswith(prefix) or not path.endswith("/"):
                raise ValueError("invalid execution prefix")
            ids.append(path[len(prefix):-1])
        if len(ids) > max_scan:
            break
        if not page["IsTruncated"]:
            return tuple(ids)
        params["ContinuationToken"] = page["NextContinuationToken"]
    raise ValueError("PR execution history exceeds plan lookup budget")


def list_text_prefix(
    bucket: str,
    prefix: str,
    max_bytes: int,
    allowed_content_types: frozenset[str],
    read_names: frozenset[str] | None = None,
    checksums: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read approved, bounded text artifacts beneath one execution prefix.

    The caller receives a bounded rejection marker rather than an untrusted body.
    With ``read_names``, any other object is listed with "" and is not downloaded.
    With ``checksums``, a text is returned only when its bytes have the SHA-256 under its name.
    """
    client = s3_client()

    def read_text(item: dict[str, Any]) -> str:
        key, size = item["Key"], item["Size"]
        if size > max_bytes:
            return "[artifact rejected: exceeds size limit]"
        name = key.removeprefix(prefix)
        if read_names is not None and name not in read_names:
            return ""
        if checksums is not None and name not in checksums:
            return UNVERIFIED_TEXT
        response = client.get_object(Bucket=bucket, Key=key)
        content_type = response.get("ContentType", "application/octet-stream").split(";", 1)[0]
        if content_type not in allowed_content_types:
            return "[artifact rejected: unsupported content type]"
        body = response["Body"].read(max_bytes + 1)
        if len(body) > max_bytes:
            return "[artifact rejected: exceeds size limit]"
        if checksums is not None and hashlib.sha256(body).hexdigest() != checksums[name]:
            return UNVERIFIED_TEXT
        return body.decode("utf-8", errors="replace")

    items = client.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
    names = [item["Key"].removeprefix(prefix) for item in items]
    with ThreadPoolExecutor(max_workers=8) as pool:
        # map gives the texts in listing order, and raises the first error in that order.
        return dict(zip(names, pool.map(read_text, items)))
