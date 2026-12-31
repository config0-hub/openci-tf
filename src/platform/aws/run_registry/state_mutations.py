# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The latest successful apply or destroy of each Terraform state."""

from __future__ import annotations

import time
from typing import Any

from botocore.exceptions import ClientError  # type: ignore[import-not-found]

from . import _shared
from ._shared import _normalize, expire_ttl, is_expired
from .keys import state_mutation_pk, state_mutation_sk


def put_state_mutation(
    *,
    trigger_id: str,
    repo_name: str,
    state_location: str,
    run_id: str,
    folder: str,
    action: str,
    pr_number: int,
    submitted_at: float,
) -> None:
    """Keep one row per state. A later mutation replaces it, a replay or late write does not."""
    if action not in {"apply", "destroy"}:
        raise ValueError("state mutation action must be apply or destroy")
    now = int(time.time())
    sort_key = f"{submitted_at:020.6f}#{run_id}"
    try:
        _shared._table().put_item(
            Item={
                "pk": state_mutation_pk(trigger_id, repo_name, state_location),
                "sk": state_mutation_sk(),
                "run_id": run_id,
                "folder": folder,
                "action": action,
                "pr_number": pr_number,
                "completed_at": now,
                "mutation_sort_key": sort_key,
                "expire_ttl": expire_ttl(now),
            },
            ConditionExpression=(
                "attribute_not_exists(mutation_sort_key) OR mutation_sort_key < :mutation_sort_key"
            ),
            ExpressionAttributeValues={":mutation_sort_key": sort_key},
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise


def get_state_mutation(
    *, trigger_id: str, repo_name: str, state_location: str
) -> dict[str, Any] | None:
    item = _normalize(
        _shared._table()
        .get_item(
            Key={
                "pk": state_mutation_pk(trigger_id, repo_name, state_location),
                "sk": state_mutation_sk(),
            },
            ConsistentRead=True,
        )
        .get("Item")
    )
    if not item or is_expired(item):
        return None
    return item
