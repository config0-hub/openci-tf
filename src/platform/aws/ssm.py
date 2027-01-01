# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AWS SSM Parameter Store helpers."""

from __future__ import annotations

from functools import lru_cache

import boto3

from src.platform.aws.clone_token import validate_clone_token_path
from src.platform.aws.infracost_key import validate_infracost_key_path
from src.platform.github.app_auth import STATUS_PERMISSIONS, resolve_github_token


@lru_cache(maxsize=1)
def _ssm_client():
    return boto3.client("ssm")


def get_parameter(path: str, with_decryption: bool = True) -> str:
    """Fetch a single SSM parameter value."""
    resp = _ssm_client().get_parameter(Name=path, WithDecryption=with_decryption)
    return resp["Parameter"]["Value"]


def get_github_token(ssm_path: str) -> str:
    """Return the token for GitHub calls and pinned clones.

    A stored personal access token is returned as is. A stored GitHub App credential is
    exchanged for a new installation token on every call, so nothing outlives one handler.
    """
    return resolve_github_token(get_parameter(validate_clone_token_path(ssm_path)))


def get_commit_status_token(ssm_path: str) -> str:
    """Return the token for commit statuses. For a GitHub App it can do nothing else.

    GitHub refuses it when the App was not granted that permission. Runs do not need it.
    """
    raw = get_parameter(validate_clone_token_path(ssm_path))
    return resolve_github_token(raw, permissions=STATUS_PERMISSIONS)


def get_infracost_api_key(ssm_path: str) -> str:
    """Fetch a validated Infracost API key from SSM."""
    return get_parameter(validate_infracost_key_path(ssm_path)).strip()
