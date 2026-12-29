# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep the requested action, saved plan and drift exit status under runner control."""

from src.core.errors import ConfigValidationError


def validate_plan_flag(flag: str) -> None:
    """Check one argv entry without splitting or interpreting literal values."""
    # Bash drops embedded NULs when reading the generated script. OpenTofu
    # trims surrounding whitespace and both CLIs accept two leading dashes.
    if "\x00" in flag:
        raise ConfigValidationError("extra_flags may not contain NUL bytes")
    arg = flag.strip()
    if arg == "help":
        raise ConfigValidationError("extra_flags may not request CLI help")
    if not arg.startswith("-"):
        return
    option, separator, value = arg.lstrip("-").partition("=")
    if option in {"lock", "refresh"}:
        if not separator or value.lower() in {"true", "t", "1"}:
            return
        raise ConfigValidationError(f"extra_flags may not disable -{option}")
    if option in {"destroy", "refresh-only", "detailed-exitcode", "state", "out"}:
        raise ConfigValidationError(f"extra_flags may not override the managed plan -{option}")
    # Help/version can exit zero without executing plan at all.
    if option in {"help", "h", "version", "v"}:
        raise ConfigValidationError("extra_flags may not request CLI help or version")
