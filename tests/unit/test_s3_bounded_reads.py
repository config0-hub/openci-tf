# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the four bounded S3 readers return and raise, by type and text."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone

import pytest
from botocore.exceptions import ClientError

from src.core.errors import DoneMarkerTooLargeError, MalformedResultError
from src.domain.engine.artifact_limits import MAX_DONE_MARKER_BYTES
from src.platform.aws import s3
from src.services.run_folder import poll_done

LIMIT = 16
MODIFIED = datetime(2026, 8, 7, tzinfo=timezone.utc)

READERS = {
    "bytes": lambda: s3.get_object_bytes("bucket", "key", LIMIT),
    "json": lambda: s3.get_bounded_json("bucket", "key", LIMIT),
    "json_meta": lambda: s3.get_bounded_json_with_meta("bucket", "key", LIMIT),
    "text": lambda: s3.get_bounded_text(
        "bucket", "key", LIMIT, frozenset({"application/json"})
    ),
}

EXACT = b'{"a":"12345678"}'
OVER = b'{"a":"123456789"}'


class _Body(io.BytesIO):
    reads = 0

    def read(self, *args):
        self.reads += 1
        return super().read(*args)


class _Client:
    """One object, described the same way by HEAD and by GET. None is a missing object."""

    def __init__(self, body, *, content_type="application/json", declared=None):
        self.requests = []
        self.body = None if body is None else _Body(body)
        self.answer = None if body is None else {
            "ContentLength": len(body) if declared is None else declared,
            "ContentType": content_type,
            "LastModified": MODIFIED,
            "VersionId": "v1",
        }

    def head_object(self, **_kwargs):
        self.requests.append("HEAD")
        if self.answer is None:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return dict(self.answer)

    def get_object(self, **_kwargs):
        self.requests.append("GET")
        if self.answer is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject")
        return {**self.answer, "Body": self.body}


def _use(monkeypatch, client):
    monkeypatch.setattr(s3.boto3, "client", lambda *_args, **_kwargs: client)
    return client


def _meta(length, content_type="application/json"):
    return {
        "version_id": "v1",
        "last_modified": MODIFIED,
        "content_type": content_type,
        "content_length": length,
    }


STORED = {
    "missing": {"body": None},
    "exact_limit": {"body": EXACT},
    "declared_over": {"body": OVER},
    # The object says it fits, and the body is one byte longer than the limit.
    "body_over": {"body": OVER, "declared": LIMIT},
    "bad_json": {"body": b"not json"},
    "not_an_object": {"body": b"[1]"},
    "forbidden_type": {"body": b'{"a":1}', "content_type": "text/html"},
}

OBJECT_TOO_LARGE = s3.ObjectTooLargeError("object exceeds 16 bytes: s3://bucket/key")
SIDECAR_TOO_LARGE = s3.ObjectTooLargeError("JSON sidecar exceeds 16 bytes: s3://bucket/key")
JSON_TOO_LARGE = s3.ObjectTooLargeError("JSON object exceeds 16 bytes: s3://bucket/key")
ARTIFACT_TOO_LARGE = s3.ObjectTooLargeError("artifact exceeds 16 bytes")

TABLE = [
    ("bytes", "missing", None),
    ("bytes", "exact_limit", EXACT),
    ("bytes", "declared_over", OBJECT_TOO_LARGE),
    ("bytes", "body_over", OBJECT_TOO_LARGE),
    ("bytes", "bad_json", b"not json"),
    ("bytes", "not_an_object", b"[1]"),
    ("bytes", "forbidden_type", b'{"a":1}'),
    ("json", "missing", None),
    ("json", "exact_limit", {"a": "12345678"}),
    ("json", "declared_over", SIDECAR_TOO_LARGE),
    ("json", "body_over", SIDECAR_TOO_LARGE),
    ("json", "bad_json", json.JSONDecodeError("Expecting value", "not json", 0)),
    ("json", "not_an_object", TypeError("JSON sidecar must be an object")),
    ("json", "forbidden_type", {"a": 1}),
    ("json_meta", "missing", (None, None)),
    ("json_meta", "exact_limit", ({"a": "12345678"}, _meta(16))),
    ("json_meta", "declared_over", JSON_TOO_LARGE),
    ("json_meta", "body_over", JSON_TOO_LARGE),
    ("json_meta", "bad_json", ValueError("malformed JSON object: s3://bucket/key")),
    ("json_meta", "not_an_object", TypeError("JSON object must be an object")),
    ("json_meta", "forbidden_type", ({"a": 1}, _meta(7, "text/html"))),
    ("text", "missing", None),
    ("text", "exact_limit", ("application/json", EXACT.decode())),
    ("text", "declared_over", ARTIFACT_TOO_LARGE),
    ("text", "body_over", ARTIFACT_TOO_LARGE),
    ("text", "bad_json", ("application/json", "not json")),
    ("text", "not_an_object", ("application/json", "[1]")),
    ("text", "forbidden_type", ValueError("artifact content type is not allowed")),
]


@pytest.mark.parametrize(
    ("reader", "case", "expected"), TABLE, ids=[f"{row[0]}-{row[1]}" for row in TABLE]
)
def test_bounded_read_errors_type_and_text(monkeypatch, reader, case, expected):
    client = _use(monkeypatch, _Client(**STORED[case]))

    if not isinstance(expected, Exception):
        assert READERS[reader]() == expected
        return
    with pytest.raises(type(expected)) as caught:
        READERS[reader]()
    # Only the two size errors have their own type.
    assert type(caught.value) is type(expected)
    assert str(caught.value) == str(expected)
    if case in {"declared_over", "forbidden_type"}:
        assert client.body.reads == 0


@pytest.mark.parametrize(
    ("reader", "case", "requests"),
    [
        ("bytes", "exact_limit", ["GET"]),
        ("bytes", "missing", ["GET"]),
        ("json", "exact_limit", ["GET"]),
        ("json", "missing", ["GET"]),
        ("json_meta", "exact_limit", ["HEAD", "GET"]),
        ("json_meta", "missing", ["HEAD"]),
        ("text", "exact_limit", ["GET"]),
        ("text", "missing", ["GET"]),
    ],
)
def test_requests_of_one_bounded_read(monkeypatch, reader, case, requests):
    client = _use(monkeypatch, _Client(**STORED[case]))

    READERS[reader]()

    assert client.requests == requests


@pytest.mark.parametrize("case", ["declared_over", "body_over", "forbidden_type"])
def test_a_refused_body_is_closed(monkeypatch, case):
    client = _use(monkeypatch, _Client(**STORED[case]))

    with pytest.raises(ValueError):
        READERS["text"]()

    assert client.body.closed


def test_body_longer_than_declared_is_a_plain_value_error(monkeypatch):
    _use(monkeypatch, _Client(b'{"a":1}', declared=4))

    with pytest.raises(ValueError) as caught:
        READERS["json_meta"]()

    assert type(caught.value) is ValueError
    assert str(caught.value) == "JSON object exceeds declared content length: s3://bucket/key"


PROBE_EVENT = {
    "exec_id": "run",
    "attempt": 0,
    "deadline_at": "2099-01-01T00:00:00Z",
    "submitted_at": 1_700_000_000.0,
    "done_baseline_version_id": None,
}


def test_probe_reports_a_marker_over_the_limit_as_too_large(monkeypatch):
    _use(monkeypatch, _Client(b"{}", declared=MAX_DONE_MARKER_BYTES + 1))
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")

    with pytest.raises(DoneMarkerTooLargeError) as caught:
        poll_done.handler(PROBE_EVENT, None)

    assert str(caught.value) == (
        f"JSON object exceeds {MAX_DONE_MARKER_BYTES} bytes: s3://done/run/done"
    )


@pytest.mark.parametrize("bucket", ["done", "done-bytes"])
def test_probe_reports_a_body_longer_than_declared_as_malformed(monkeypatch, bucket):
    """The name of the bucket does not change which error the probe reports."""
    _use(monkeypatch, _Client(b'{"a":1}', declared=4))
    monkeypatch.setenv("DONE_BUCKET_NAME", bucket)

    with pytest.raises(MalformedResultError) as caught:
        poll_done.handler(PROBE_EVENT, None)

    assert str(caught.value) == (
        f"JSON object exceeds declared content length: s3://{bucket}/run/done"
    )
