# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""DynamoDB helpers for repository settings and target-account aliases."""
from __future__ import annotations

import os
import re

from src.core.models import RepoSettings
from src.platform.aws.dynamo_resource import dynamodb_resource
from src.platform.aws.ssm import get_parameter

_CONFIG0_MUTATION_DISPATCH_PK = "config0_mutation_dispatch"
_PLAN_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_VALID_MUTATION_EXECUTORS = frozenset({"lambda", "codebuild"})
_VALID_MUTATION_ACTIONS = frozenset({"apply", "destroy"})


def _table(table_name: str):
    return dynamodb_resource().Table(table_name)


def _settings_table_name() -> str:
    return os.environ.get("SETTINGS_TABLE_NAME") or f"{os.environ['PROJECT_NAME']}-settings"


def config0_mutation_dispatch_sk(
    *,
    source_plan_run_id: str,
    folder: str,
    action: str,
    plan_sha256: str,
) -> str:
    if not source_plan_run_id or not folder:
        raise ValueError("mutation dispatch key requires source plan run id and folder")
    if action not in _VALID_MUTATION_ACTIONS:
        raise ValueError("mutation dispatch key action must be apply or destroy")
    if not isinstance(plan_sha256, str) or not _PLAN_SHA256.fullmatch(plan_sha256):
        raise ValueError("mutation dispatch key requires a 64-character plan_sha256")
    return f"{source_plan_run_id}\x1f{folder}\x1f{action}\x1f{plan_sha256}"


def get_config0_mutation_execution_target(
    *,
    source_plan_run_id: str,
    folder: str,
    action: str,
    plan_sha256: str,
    table_name: str | None = None,
) -> str:
    """Read Config0's trusted per-approval executor choice from the settings table."""
    sk = config0_mutation_dispatch_sk(
        source_plan_run_id=source_plan_run_id,
        folder=folder,
        action=action,
        plan_sha256=plan_sha256,
    )
    item = (
        _table(table_name or _settings_table_name())
        .get_item(Key={"pk": _CONFIG0_MUTATION_DISPATCH_PK, "sk": sk})
        .get("Item")
    )
    if not item:
        raise ValueError(
            "no trusted Config0 executor selection for this approved plan; "
            "Config0 must write the selection to the settings table before dispatch"
        )
    stored_digest = item.get("plan_sha256")
    if stored_digest != plan_sha256:
        raise ValueError("trusted Config0 executor selection plan digest mismatch")
    target = item.get("execution_target")
    if target not in _VALID_MUTATION_EXECUTORS:
        raise ValueError("trusted Config0 executor selection is malformed")
    return str(target)


def get_repo_settings(
    trigger_id: str,
    table_name: str = os.environ.get("SETTINGS_TABLE_NAME", "openci-tf-settings"),
    *,
    with_webhook_secret: bool = True,
) -> RepoSettings:
    """Fetch repository settings, decrypting the webhook secret only when required."""
    item = _table(table_name).get_item(Key={"pk": "repo", "sk": trigger_id}).get("Item")
    if not item:
        raise ValueError(f"No settings found for trigger_id={trigger_id!r}")
    return RepoSettings(
        trigger_id=item["sk"], repo_name=item["repo_name"], git_url=item["git_url"],
        ssm_openci_tf_github_token=item.get("ssm_openci_tf_github_token", ""),
        secret=(
            get_parameter(item["webhook_secret_ssm"]).strip()
            if with_webhook_secret and item.get("webhook_secret_ssm")
            else ""
        ),
        aws_default_region=item.get("aws_default_region", "us-east-1"),
        ssm_infracost_api_key=item.get("ssm_infracost_api_key", ""), upstream_urls=item.get("upstream_urls", {}),
        require_approval=item.get("require_approval", False) is True,
        auto_plan=item.get("auto_plan", False) is True,
    )


def get_account_alias(alias: str, table_name: str = os.environ.get("SETTINGS_TABLE_NAME", "openci-tf-settings")) -> dict:
    item = _table(table_name).get_item(Key={"pk": "account", "sk": alias}).get("Item")
    if not item:
        raise ValueError(f"Unknown account alias: {alias!r}")
    return item


def get_allowed_state_pairs(
    repo_name: str,
    table_name: str = os.environ.get("SETTINGS_TABLE_NAME", "openci-tf-settings"),
) -> frozenset[str]:
    """Return the registered ``bucket/key`` state pairs for one repository.

    Folder configs overriding ``state_bucket``/``state_key`` may only use pairs
    registered here; an absent item means no overrides are registered.
    """
    item = (
        _table(table_name)
        .get_item(Key={"pk": "allowed_state_pairs", "sk": repo_name})
        .get("Item")
    )
    if not item:
        return frozenset()
    pairs = item.get("pairs")
    if not isinstance(pairs, (list, set, frozenset)) or not all(
        isinstance(pair, str) and pair for pair in pairs
    ):
        raise ValueError(
            f"allowed_state_pairs item for {repo_name!r} must hold a non-empty string pair list"
        )
    return frozenset(pairs)
