# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Typed DynamoDB table access for registry and lock helpers."""
from __future__ import annotations

from functools import lru_cache
from typing import Any, Protocol, cast

import boto3


class DynamoTable(Protocol):
    name: str
    meta: Any

    def get_item(self, **kwargs: Any) -> dict[str, Any]: ...
    def put_item(self, **Item: Any) -> dict[str, Any]: ...
    def update_item(self, **kwargs: Any) -> dict[str, Any]: ...
    def query(self, **kwargs: Any) -> dict[str, Any]: ...


@lru_cache(maxsize=1)
def dynamodb_resource() -> Any:
    """Return the DynamoDB resource this process keeps. Build table objects per call."""
    return boto3.resource("dynamodb")


def dynamo_table(name: str) -> DynamoTable:
    return cast(DynamoTable, dynamodb_resource().Table(name))


@lru_cache(maxsize=1)
def dynamo_client() -> Any:
    """Return an unmodified low-level client for pre-serialized transactions."""
    return boto3.client("dynamodb")
