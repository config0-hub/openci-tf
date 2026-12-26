# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pytest collection boundaries for immutable repository fixtures."""

import os

import pytest

from src.platform.aws import audit_lock, dynamo, dynamo_resource, engine, s3, ssm, sts

collect_ignore_glob = ["fixtures/**/tests/test_*.py"]

_CLIENT_MODULES = (audit_lock, dynamo, dynamo_resource, engine, s3, ssm, sts)


def _clear_client_caches():
    for module in _CLIENT_MODULES:
        for value in list(vars(module).values()):
            if hasattr(value, "cache_clear"):
                value.cache_clear()


@pytest.fixture(autouse=True)
def _no_client_from_another_test():
    """An AWS client is kept for the life of a Lambda, but never from test to test."""
    _clear_client_caches()
    yield
    _clear_client_caches()


@pytest.fixture(autouse=True)
def _stub_run_registry_lookup_for_unit_tests(monkeypatch):
    """Unit tests set RUN_REGISTRY_TABLE_NAME without AWS; default to no PR context."""

    def _get_run(_run_id: str):
        if os.environ.get("RUN_REGISTRY_TABLE_NAME"):
            return None
        raise AssertionError("unexpected run registry lookup without RUN_REGISTRY_TABLE_NAME")

    monkeypatch.setattr(
        "src.domain.engine.run_artifact_layout.get_run",
        _get_run,
    )
