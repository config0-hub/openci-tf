# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Backward-compatible imports for synthetic settings dispatch tests."""

from tests.helpers.synthetic_settings_dynamodb import (
    SyntheticSettingsDynamodb,
    config0_writer_put_selection,
    install_config0_dispatch_table,
    install_synthetic_settings_dynamodb,
    register_trusted_selection,
)

__all__ = [
    "SyntheticSettingsDynamodb",
    "config0_writer_put_selection",
    "install_config0_dispatch_table",
    "install_synthetic_settings_dynamodb",
    "register_trusted_selection",
]