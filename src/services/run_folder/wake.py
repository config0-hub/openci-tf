# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""End a folder's wait early when its done marker lands in S3.

This is only a hint: the next probe reads the marker and decides what it means.
"""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import unquote_plus

from src.platform.aws import engine
from src.platform.aws.dynamo_resource import dynamo_client


def handler(event: dict[str, Any], _context: object) -> None:
    """Wake the task that waits for each new ``<exec_id>/done`` object."""
    # The test message that S3 sends for a new notification has no records.
    for record in event.get("Records", []):
        exec_id, _, name = unquote_plus(record["s3"]["object"]["key"]).rpartition("/")
        if name != "done" or not exec_id or "/" in exec_id:
            continue
        row = dynamo_client().get_item(
            TableName=os.environ["RUN_REGISTRY_TABLE_NAME"],
            Key={"pk": {"S": f"wake#{exec_id}"}, "sk": {"S": "meta"}},
            ConsistentRead=True,
        ).get("Item")
        if row is not None:
            engine.wake_waiting_task(row["task_token"]["S"])
