# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The lease that the resolve handler takes on each folder lock."""
from __future__ import annotations

import inspect
import time
from pathlib import Path
from typing import Any

import boto3
import pytest
from boto3.dynamodb.types import TypeDeserializer

from src.domain.deadlines import deadline_epoch
from src.domain.locks import run_lock
from src.domain.locks.run_lock import LOCK_CLOSER_MARGIN_SECONDS
from src.services.resolve import validate_and_resolve

_NOW = 1_800_000_000
_ENGINE_OVERHEAD_SECONDS = 140


class _Aws:
    """One settings row for the alias, and the lock rows that are written."""

    name = "locks"

    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []

    def resource(self, _service: str, **_kwargs: Any) -> "_Aws":
        return self

    def Table(self, _name: str) -> "_Aws":
        return self

    def client(self, _service: str, **_kwargs: Any) -> "_Aws":
        return self

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        assert Key == {"pk": "account", "sk": "target"}
        return {
            "Item": {
                "account_id": "123456789012",
                "role_name": "openci-tf-executor-readonly",
                "external_id": "openci-tf-0123456789abcdef",
                "max_ttl": 3600,
            }
        }

    def get_parameter(self, **_kwargs: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "token"}}

    def transact_write_items(self, *, TransactItems: list[dict[str, Any]]) -> None:
        decode = TypeDeserializer().deserialize
        for operation in TransactItems:
            self.puts.append(
                {
                    key: decode(value)
                    for key, value in operation["Put"]["Item"].items()
                }
            )


def test_lease_covers_deadline_and_ttl_through_the_production_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    timeouts = {"infra/short": 300, "infra/long": 900}
    for folder, timeout in timeouts.items():
        config = tmp_path / folder / ".openci_tf" / "config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(
            f"account_alias: target\ntimeout: {timeout}\n", encoding="utf-8"
        )
    aws = _Aws()
    monkeypatch.setattr(boto3, "resource", aws.resource)
    monkeypatch.setattr(boto3, "client", aws.client)
    monkeypatch.setattr(time, "time", lambda: float(_NOW))
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.setattr(
        validate_and_resolve, "shallow_clone", lambda *_a, **_k: str(tmp_path)
    )
    monkeypatch.setattr(validate_and_resolve, "cleanup_clone", lambda *_a: None)
    monkeypatch.setattr(
        validate_and_resolve, "resolve_rules", lambda *_a, **_k: (None, None)
    )
    leases: list[dict[str, Any]] = []
    acquire = run_lock.acquire

    def recording_acquire(*args: Any, **kwargs: Any) -> None:
        bound = inspect.signature(acquire).bind(*args, **kwargs)
        leases.append(dict(bound.arguments))
        acquire(*args, **kwargs)

    monkeypatch.setattr(run_lock, "acquire", recording_acquire)

    resolved = validate_and_resolve.handler(
        {
            "run_id": "r" * 32,
            "action": "plan",
            "folders": list(timeouts),
            "all_flag": False,
            "affected_flag": False,
            "notification_target": {"type": "github_pr", "pr_number": 7},
            "webhook_info": {
                "repo_name": "org/repo",
                "commit_hash": "a" * 40,
                "trigger_id": "trigger-1",
                "pr_number": 7,
            },
            "settings": {
                "git_url": "https://github.com/org/repo.git",
                "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
                "ssm_infracost_api_key": "",
                "upstream_urls": {
                    "tofu": "https://downloads.example/tofu",
                    "tfsec": "https://downloads.example/tfsec",
                    "infracost": "https://downloads.example/infracost",
                },
            },
        },
        object(),
    )

    deadline_at = resolved["deadline_at"]
    # The longest folder sets the run deadline, and every lock must outlast it.
    assert deadline_epoch(deadline_at) == _NOW + 900 + _ENGINE_OVERHEAD_SECONDS
    assert [lease["folder"] for lease in leases] == list(timeouts)
    for lease in leases:
        assert lease["now"] == _NOW
        expected = (
            max(_NOW + lease["ttl"], deadline_epoch(deadline_at))
            + LOCK_CLOSER_MARGIN_SECONDS
        )
        assert expected == _NOW + 900 + _ENGINE_OVERHEAD_SECONDS + 3600
        rows = [
            row
            for row in aws.puts
            if row["sk"].endswith(f"org/repo/{lease['folder']}")
        ]
        assert [row["pk"] for row in rows] == ["lock", f"run-locks#{'r' * 32}"]
        assert [row["expires_at"] for row in rows] == [expected, expected]
        assert [row["deadline_at"] for row in rows] == [deadline_at, deadline_at]
