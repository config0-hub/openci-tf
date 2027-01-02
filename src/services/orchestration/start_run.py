# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared orchestration entry for webhook and API ingress."""
from __future__ import annotations

import json
import os
from typing import Any

import boto3
from botocore.exceptions import ClientError

from src.core.models import RepoSettings
from src.domain.run.fingerprint import request_fingerprint
from src.domain.run.request import RunRequest, run_request_folder_flags
from src.platform.aws.run_registry.keys import (
    repo_gsi_pk,
    repo_gsi_sk,
    run_meta_sk,
    run_pk,
    terminal_rank,
)
from src.platform.aws.dynamo import get_repo_settings
from src.domain.engine.outer_execution_id import compose_outer_run_id
from src.platform.aws.run_registry import (
    attach_sfn_execution_arn,
    claim_idempotent_run,
    expire_ttl,
    get_run,
    update_run_status,
)


class OrchestrationError(RuntimeError):
    """Raised when run orchestration cannot proceed."""


MUTATION_OPTIONAL_INPUT_KEYS = (
    "requested_comment_id",
    "requested_comment_body",
    "intent_comment_id",
    "consumed_confirm_token",
)

_READ_LANE_ARN_ENV = {
    "plan": "PLAN_STEP_FUNCTION_ARN",
    "plan_destroy": "PLAN_DESTROY_STEP_FUNCTION_ARN",
    "drift": "DRIFT_STEP_FUNCTION_ARN",
    "report": "REPORT_STEP_FUNCTION_ARN",
}

_INTENT_REQUEST_ARN_ENV = {
    "apply": "APPLY_REQUEST_STEP_FUNCTION_ARN",
    "destroy": "DESTROY_REQUEST_STEP_FUNCTION_ARN",
}

_CONFIRM_ARN_ENV = {
    "apply": "APPLY_STEP_FUNCTION_ARN",
    "destroy": "DESTROY_STEP_FUNCTION_ARN",
}


def _settings_dict(settings: RepoSettings) -> dict[str, Any]:
    return {
        "trigger_id": settings.trigger_id,
        "repo_name": settings.repo_name,
        "git_url": settings.git_url,
        "ssm_openci_tf_github_token": settings.ssm_openci_tf_github_token,
        "aws_default_region": settings.aws_default_region,
        "ssm_infracost_api_key": settings.ssm_infracost_api_key,
        "upstream_urls": settings.upstream_urls,
    }


def _webhook_info_from_run_request(request: RunRequest, settings: RepoSettings) -> dict[str, Any]:
    info: dict[str, Any] = {
        "event_type": "api" if request.ingress_source == "api" else request.ingress_source,
        "action": request.action,
        "repo_name": settings.repo_name,
        "commit_hash": request.commit_hash,
        "trigger_id": request.trigger_id,
        "ingress_source": request.ingress_source,
        "idempotency_key": request.idempotency_key,
        "notification_target": request.notification_target.to_dict(),
    }
    if request.notification_target.type == "github_pr" and request.notification_target.pr_number is not None:
        info["pr_number"] = request.notification_target.pr_number
    github_metadata = getattr(request, "github_metadata", None)
    if isinstance(github_metadata, dict):
        info.update(github_metadata)
    return info


def build_step_function_input(request: RunRequest, settings: RepoSettings, run_id: str) -> dict[str, Any]:
    folders, all_flag, affected_flag = run_request_folder_flags(request)
    payload: dict[str, Any] = {
        "run_request": request.to_dict(),
        "run_id": run_id,
        "webhook_info": _webhook_info_from_run_request(request, settings),
        "settings": _settings_dict(settings),
        "action": request.action,
        "folders": folders,
        "all_flag": all_flag,
        "affected_flag": affected_flag,
        "ingress_source": request.ingress_source,
        "notification_target": request.notification_target.to_dict(),
    }
    if request.pipeline is not None:
        payload["pipeline"] = request.pipeline
    if request.pipeline_step is not None:
        payload["pipeline_step"] = request.pipeline_step
    github_metadata = getattr(request, "github_metadata", None)
    if isinstance(github_metadata, dict):
        if github_metadata.get("intent_create"):
            payload["intent_create"] = True
        if github_metadata.get("intent_confirm"):
            payload["intent_confirm"] = True
        if github_metadata.get("confirm_token"):
            payload["confirm_token"] = github_metadata["confirm_token"]
        if github_metadata.get("intent_confirm"):
            # The mutation renderer's Parameters read these paths on every
            # route, including failures before confirm_handler fills them.
            for key in MUTATION_OPTIONAL_INPUT_KEYS:
                payload.setdefault(key, None)
    return payload


def _deterministic_execution_name(run_id: str) -> str:
    return run_id[:80]


def _reconcile_execution_arn(execution_name: str, sfn_arn: str) -> str:
    client = boto3.client("stepfunctions")
    machine_name = sfn_arn.rsplit(":", 1)[-1]
    execution_arn = f"{sfn_arn.rsplit(':', 2)[0]}:execution:{machine_name}:{execution_name}"
    history = client.describe_execution(executionArn=execution_arn)
    return str(history.get("executionArn") or execution_arn)


def _required_env_arn(variable: str) -> str:
    arn = os.environ.get(variable, "")
    if not arn:
        raise OrchestrationError(f"{variable} is not configured")
    return arn


def _step_function_arn_for_request(request: RunRequest) -> str:
    github_metadata = getattr(request, "github_metadata", None) or {}
    action = request.action
    if github_metadata.get("intent_confirm") and action in _CONFIRM_ARN_ENV:
        return _required_env_arn(_CONFIRM_ARN_ENV[action])
    if github_metadata.get("intent_create") and action in _INTENT_REQUEST_ARN_ENV:
        return _required_env_arn(_INTENT_REQUEST_ARN_ENV[action])
    env_key = _READ_LANE_ARN_ENV.get(action)
    if env_key:
        return _required_env_arn(env_key)
    legacy = os.environ.get("STEP_FUNCTION_ARN", "")
    if legacy:
        return legacy
    raise OrchestrationError("no Step Functions ARN is configured for this action")


def _pinned_outer_arn(existing: dict[str, Any] | None, request: RunRequest) -> str:
    if existing:
        stored = existing.get("outer_state_machine_arn")
        if isinstance(stored, str) and stored:
            return stored
    return _step_function_arn_for_request(request)


def start_run_from_request(request: RunRequest) -> tuple[str, bool]:
    """Create or resume an idempotent run and start Step Functions when needed."""
    settings = get_repo_settings(request.trigger_id, with_webhook_secret=False)
    fingerprint = request_fingerprint(request)
    created_at = int(__import__("time").time())
    run_id = compose_outer_run_id(settings.repo_name, request.action)
    sfn_arn = _step_function_arn_for_request(request)
    run_record: dict[str, Any] = {
        "pk": run_pk(run_id),
        "sk": run_meta_sk(),
        "gsi1pk": repo_gsi_pk(request.trigger_id),
        "gsi1sk": repo_gsi_sk(created_at, run_id),
        "run_id": run_id,
        "trigger_id": request.trigger_id,
        "repo_name": settings.repo_name,
        "commit_hash": request.commit_hash,
        "action": request.action,
        "ingress_source": request.ingress_source,
        "notification_target": request.notification_target.to_dict(),
        "idempotency_key": request.idempotency_key,
        "request_fingerprint": fingerprint,
        "status": "accepted",
        "status_rank": 0,
        "created_at": created_at,
        "updated_at": created_at,
        "expire_ttl": expire_ttl(created_at),
        "outer_state_machine_arn": sfn_arn,
    }
    if request.pipeline is not None:
        run_record["pipeline"] = request.pipeline
    if request.pipeline_step is not None:
        run_record["pipeline_step"] = request.pipeline_step
    github_metadata = getattr(request, "github_metadata", None)
    if isinstance(github_metadata, dict) and github_metadata.get("comment_id") is not None:
        # Exact correlation between the originating command comment and its
        # run: readers reconcile runs by this id, never by timestamp windows.
        run_record["command_comment_id"] = github_metadata["comment_id"]
    if isinstance(github_metadata, dict):
        for key in ("requested_by", "confirmed_by", "request_source"):
            if github_metadata.get(key):
                run_record[key] = github_metadata[key]
    run_id, created = claim_idempotent_run(
        request.trigger_id,
        request.idempotency_key,
        request_fingerprint=fingerprint,
        run_record=run_record,
    )
    existing = get_run(run_id)
    if existing and existing.get("sfn_execution_arn"):
        return run_id, False
    sfn_arn = _pinned_outer_arn(existing, request)
    payload = build_step_function_input(request, settings, run_id)
    execution_name = _deterministic_execution_name(run_id)
    client = boto3.client("stepfunctions")
    try:
        response = client.start_execution(
            stateMachineArn=sfn_arn,
            name=execution_name,
            input=json.dumps(payload),
        )
        execution_arn = str(response.get("executionArn") or "")
    except ClientError as error:
        if error.response["Error"]["Code"] != "ExecutionAlreadyExists":
            raise OrchestrationError("failed to start orchestration") from error
        execution_arn = _reconcile_execution_arn(execution_name, sfn_arn)
    try:
        attach_sfn_execution_arn(run_id, execution_arn)
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise OrchestrationError("failed to attach orchestration ARN") from error
    try:
        update_run_status(run_id, "running")
    except ClientError as error:
        if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise OrchestrationError("failed to mark run running") from error
        record = get_run(run_id)
        if not record:
            raise OrchestrationError("run missing after running transition rejection") from error
        if record.get("sfn_execution_arn") != execution_arn:
            raise OrchestrationError("run already terminal with different execution ARN") from error
        if terminal_rank(str(record.get("status") or "")) < terminal_rank("running"):
            raise OrchestrationError("run already terminal before running transition") from error
    return run_id, created