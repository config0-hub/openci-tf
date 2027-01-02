# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""In-memory DynamoDB stand-in for openci-tf-settings contract tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from src.platform.aws import dynamo

_DISPATCH_PK = "config0_mutation_dispatch"


@dataclass
class SyntheticSettingsDynamodb:
    """Records table names and keys like boto3 would, without network I/O."""

    tables: dict[str, dict[tuple[str, str], dict[str, Any]]] = field(default_factory=dict)
    get_item_calls: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    put_item_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def table(self, name: str) -> _Table:
        if name not in self.tables:
            self.tables[name] = {}
        return _Table(self, name)

    def resource(self) -> SimpleNamespace:
        return SimpleNamespace(Table=self.table)


class _Table:
    def __init__(self, store: SyntheticSettingsDynamodb, name: str) -> None:
        self._store = store
        self._name = name

    def get_item(self, *, Key: dict[str, str]) -> dict[str, Any]:
        self._store.get_item_calls.append((self._name, dict(Key)))
        rows = self._store.tables.setdefault(self._name, {})
        item = rows.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item is not None else {}

    def put_item(
        self,
        *,
        Item: dict[str, Any],
        ConditionExpression: str | None = None,
    ) -> None:
        self._store.put_item_calls.append(
            {"table": self._name, "item": dict(Item), "condition": ConditionExpression}
        )
        pk, sk = Item["pk"], Item["sk"]
        rows = self._store.tables.setdefault(self._name, {})
        key = (pk, sk)
        if ConditionExpression and "attribute_not_exists" in ConditionExpression and key in rows:
            raise _ConditionalCheckFailed()
        rows[key] = dict(Item)


class _ConditionalCheckFailed(Exception):
    pass


def install_synthetic_settings_dynamodb(
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings_table_name: str | None = None,
    project_name: str = "openci-tf",
) -> SyntheticSettingsDynamodb:
    store = SyntheticSettingsDynamodb()
    monkeypatch.setenv("PROJECT_NAME", project_name)
    if settings_table_name is None:
        monkeypatch.delenv("SETTINGS_TABLE_NAME", raising=False)
    else:
        monkeypatch.setenv("SETTINGS_TABLE_NAME", settings_table_name)
    monkeypatch.setattr(
        "src.platform.aws.dynamo.dynamodb_resource",
        store.resource,
    )
    return store


def config0_writer_put_selection(
    store: SyntheticSettingsDynamodb,
    table_name: str,
    *,
    source_plan_run_id: str,
    folder: str,
    action: str,
    plan_sha256: str,
    execution_target: str,
) -> None:
    """Independent Config0-side write matching the private writer contract."""
    sk = dynamo.config0_mutation_dispatch_sk(
        source_plan_run_id=source_plan_run_id,
        folder=folder,
        action=action,
        plan_sha256=plan_sha256,
    )
    store.table(table_name).put_item(
        Item={
            "pk": _DISPATCH_PK,
            "sk": sk,
            "plan_sha256": plan_sha256,
            "execution_target": execution_target,
        },
        ConditionExpression="attribute_not_exists(pk)",
    )


def install_config0_dispatch_table(monkeypatch: pytest.MonkeyPatch) -> SyntheticSettingsDynamodb:
    """Legacy hook: synthetic settings table with default test table name."""
    return install_synthetic_settings_dynamodb(
        monkeypatch, settings_table_name="settings", project_name="openci-tf"
    )


def register_trusted_selection(
    store: SyntheticSettingsDynamodb,
    table_name: str,
    *,
    source_plan_run_id: str,
    folder: str,
    action: str,
    plan_sha256: str,
    execution_target: str,
) -> None:
    config0_writer_put_selection(
        store,
        table_name,
        source_plan_run_id=source_plan_run_id,
        folder=folder,
        action=action,
        plan_sha256=plan_sha256,
        execution_target=execution_target,
    )