# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Normalize integrated mutation executor choice for registry and API payloads."""


def normalize_mutation_execution_target(value: object) -> str:
    """Return the executor that runs a mutation folder. Absent values keep legacy CodeBuild wording."""
    if value == "lambda":
        return "lambda"
    return "codebuild"