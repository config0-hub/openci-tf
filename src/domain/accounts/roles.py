# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Executor selection shared by registration, alias lookup and frozen reads."""

from __future__ import annotations

import re

from src.core.errors import ConfigValidationError

_ROLE = re.compile(r"[A-Za-z0-9+=,.@_-]{1,64}")


def validate_executor_roles(role_name: str, poweruser_role_name: str | None) -> None:
    if not isinstance(role_name, str) or not _ROLE.fullmatch(role_name):
        raise ConfigValidationError(
            "account alias requires an explicit readonly role_name, normally <project>-executor-readonly"
        )
    if poweruser_role_name is not None and (
        not isinstance(poweruser_role_name, str)
        or not _ROLE.fullmatch(poweruser_role_name)
    ):
        raise ConfigValidationError("account alias has invalid poweruser_role_name")

    # Legacy IAM enable_apply is independent of the alias's mutation gate.
    reader = role_name.lower()
    if reader.endswith(("-executor-local", "-executor-remote", "-executor-poweruser")):
        raise ConfigValidationError(
            "Unsafe role_name for reads. Legacy and poweruser executors can write resources. "
            "Register the split <project>-executor-readonly role"
        )
    if poweruser_role_name and reader == poweruser_role_name.lower():
        raise ConfigValidationError(
            "role_name and poweruser_role_name must be distinct"
        )
