# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""AWS IAM-protected core API routes."""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

from botocore.exceptions import ClientError

from src.core.logging import get_logger
from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.engine.artifact_limits import (
    ALLOWED_ARTIFACT_CONTENT_TYPES,
    MAX_ARTIFACT_BYTES,
    MAX_BINARY_PLAN_BYTES,
    MAX_MANIFEST_BYTES,
)
from src.domain.engine.manifest import (
    validate_manifest_binding,
    validate_manifest_entry_name,
    validate_manifest_schema,
)
from src.domain.engine.plan_details import parse_plan_details, redact_plan_text
from src.domain.engine.plan_summary import parse_plan_summary, public_address
from src.domain.engine.run_artifact_layout import RunArtifactLayout
from src.domain.formatters.unmerged_apply import mask_stored_title
from src.domain.run.api_authorization import (
    MUTATION_ACTIONS,
    ApiAuthorizationError,
    CallerPolicy,
    authorize_admin_read,
    authorize_artifact_read,
    authorize_create_run,
    authorize_list_runs,
    authorize_mutation_history,
    authorize_read_run,
)
from src.domain.run.folder_id import decode_folder_id, encode_folder_id, folder_matches
from src.domain.run.request import RunRequestValidationError, parse_run_request
from src.platform.aws.admin_registry import (
    AdminCursorError,
    list_account_targets,
    list_active_locks,
    list_repo_registrations,
)
from src.platform.aws.dynamo_codec import normalize_dynamo_value
from src.platform.aws.run_registry import (
    IdempotencyConflictError,
    RunRegistryQueryError,
    get_folder_record,
    get_run,
    list_folder_gate_projections,
    list_folder_records,
    list_runs_authorized,
)
from src.platform.aws.s3 import (
    get_bounded_json,
    get_object_bytes,
    head_object,
    presign_get,
    read_bounded,
)
from src.services.api.artifact_access import (
    _artifact_expired,
    _artifact_layout,
    _authorized_entry_uri,
    _presign_ttl,
    _s3_parts,
)
from src.services.api.mutation_history import mutation_folder, mutation_run
from src.services.orchestration.start_run import (
    OrchestrationError,
    start_run_from_request,
)

logger = get_logger(__name__)

_MAX_INLINE_BYTES = 65_536
_PLAN_TEXT = "tf/plan.out"
_LINE_NUMBER = re.compile(r"[1-9][0-9]{0,6}", re.ASCII)
_RUN_ID = re.compile(r"^[A-Za-z0-9._=-]{1,128}$")
_WITHHELD_REASON = "The folder failed. Your access does not include the error text."
# Reasons that openci-tf writes itself. Any other stored reason can be a line that the tool printed.
_OWN_REASON = re.compile(
    r"(?:nested |engine )?execution failed|infrastructure error|missing map outcome"
    r"|malformed child execution output|inner execution returned invalid output"
    r"|step failed with exit code -?[0-9]{1,5}|execution timed out at [0-9]{1,10} seconds"
    r"|sops_key_expired|codebuild_terminal_result_missing"
    r"|codebuild_(?:failed|succeeded|timed_out|stopped)_without_result"
    r"|credential expired before retry"
    r"|done marker deadline exceeded for [A-Za-z0-9._=-]{1,128}\.[0-9a-f]{12}\.[0-9]{1,3}"
    r"|malformed done marker(?: error| step_name| step (?:status|output|exit_code|duration_seconds|contains unknown fields))?"
    r"|done marker (?:trigger_id mismatch|must be an object)"
    r"|done marker step count (?:exceeds|does not match) engine contract"
    r"|engine init handler failed|engine acknowledgement unavailable|malformed engine acknowledgement"
    r"|engine acknowledgement (?:missing status or trigger_id|trigger_id mismatch)"
    r"|codebuild state machine start missing executionArn"
    r"|action [a-z_]{1,20} not allowed in [a-z]{1,10} lane; allowed actions: [a-z_]+(?:, [a-z_]+)*"
    r"|Saved plan denied by repository rules\.|Saved plan checks failed\.",
    re.ASCII,
)
# Step Functions stores the error of a Lambda as JSON, and the registry cuts that JSON.
_LAMBDA_ERROR = re.compile(r'\{"errorMessage": ?"([^"\\]*)", ?"errorType".*', re.DOTALL)
_MISSING_ARTIFACT = re.compile(
    r'(?:\{"errorMessage": ?")?expected artifact missing: (?P<name>[A-Za-z0-9./-]{1,64})'
    r"(?:; (?:step step-0 exit_code (?P<code>-?[0-9]{1,5}), output tail: |done marker ).*"
    r'|", ?"errorType".*)?',
    re.ASCII | re.DOTALL,
)


def _json_safe(value: Any) -> Any:
    return normalize_dynamo_value(value)


def _response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"statusCode": status, "headers": {"Content-Type": "application/json"}, "body": json.dumps(_json_safe(body))}


def _error_response(status: int, message: str, *, request_id: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": message}
    if request_id:
        payload["request_id"] = request_id
    return _response(status, payload)


def _api_step_index(raw_step_index: object) -> int:
    if type(raw_step_index) is int and raw_step_index >= 1:
        return raw_step_index
    elif raw_step_index is None:
        return 1
    else:
        raise ValueError("stored step_index must be an integer >= 1")


def _hide_stored_secrets(record: dict[str, Any]) -> dict[str, Any]:
    """Redact stored text again, in a copy. A record can be older than the rule that hides its secret."""
    safe = dict(record)
    for name in ("notification_error", "failure_reason"):
        if isinstance(safe.get(name), str):
            safe[name] = redact_and_bound_terminal_evidence(safe[name])
    for name in ("outcome", "failure", "failure_details"):
        if isinstance(safe.get(name), dict):
            safe[name] = {
                key: redact_and_bound_terminal_evidence(value) if isinstance(value, (str, list, dict)) else value
                for key, value in safe[name].items()
            }
    earlier = safe.get("unmerged_apply")
    if isinstance(earlier, dict) and isinstance(earlier.get("title"), str):
        safe["unmerged_apply"] = {**earlier, "title": mask_stored_title(earlier["title"])}
    if isinstance(safe.get("resource_changes"), list):
        safe["resource_changes"] = [
            {**change, "address": public_address(change["address"])}
            if isinstance(change, dict) and isinstance(change.get("address"), str) else change
            for change in safe["resource_changes"]
        ]
    return safe


def _reason_without_output(reason: object) -> str:
    """Say why a folder failed to a caller who cannot read tool output."""
    text = reason if isinstance(reason, str) else ""
    missing = _MISSING_ARTIFACT.fullmatch(text)
    if missing and (validate_manifest_entry_name(missing["name"]) or missing["name"] == _PLAN_TEXT):
        step = f"; step step-0 exit_code {missing['code']}" if missing["code"] else ""
        return f"expected artifact missing: {missing['name']}{step}"
    wrapped = _LAMBDA_ERROR.fullmatch(text)
    own = wrapped[1] if wrapped else text
    return own if _OWN_REASON.fullmatch(own) else _WITHHELD_REASON


def _stopped_before_any_folder(row: dict[str, Any]) -> bool:
    """Resolution failed, so no tool ran. Its reason is the one that the run shows too."""
    return row.get("folder") == "config" and row.get("status") == "infrastructure_error" and not row.get("account_id")


def _run_response_record(record: dict[str, Any]) -> dict[str, Any]:
    payload = _hide_stored_secrets(record)
    if not isinstance(payload.get("pipeline"), str) or not payload.get("pipeline"):
        payload.pop("pipeline", None)
        payload.pop("step_count", None)
    return mutation_run(payload) if record.get("action") in MUTATION_ACTIONS else payload


def _folder_response_rows(
    records: list[dict[str, Any]], *, include_plan_text: bool
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        row = _hide_stored_secrets(record)
        row["step_index"] = _api_step_index(row.get("step_index"))
        if not include_plan_text:
            # These addresses come from the plan text, which this caller cannot read.
            row.pop("resource_changes", None)
            row.pop("resource_changes_truncated", None)
            if isinstance(row.get("failure_details"), dict):
                # The title, the explanation and the address come from the output too. A title can hold addresses.
                row["failure_details"] = {
                    key: value for key, value in row["failure_details"].items()
                    if key in {"stage", "file", "line", "error_count"}
                }
            outcome = row.get("outcome")
            if isinstance(outcome, dict) and "error" in outcome and not _stopped_before_any_folder(row):
                row["outcome"] = {**outcome, "error": _reason_without_output(outcome["error"])}
        folder = row.get("folder")
        if isinstance(folder, str):
            row["folder_id"] = encode_folder_id(folder)
        rows.append(row)
    return sorted(rows, key=lambda item: (item["step_index"], str(item.get("folder") or "")))


def _request_id() -> str:
    return uuid.uuid4().hex


def _parse_body(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64

        raw = base64.b64decode(raw)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if not raw:
        return {}
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise TypeError("body must be a JSON object")
    return payload


def _route_key(event: dict[str, Any]) -> str:
    ctx = event.get("requestContext") or {}
    route = ctx.get("routeKey") or event.get("routeKey") or ""
    return str(route)


def _path_params(event: dict[str, Any]) -> dict[str, str]:
    raw = event.get("pathParameters") or {}
    return {str(k): unquote(str(v)) for k, v in raw.items()}


def _query_params(event: dict[str, Any]) -> dict[str, str]:
    raw = event.get("queryStringParameters") or {}
    return {str(k): str(v) for k, v in raw.items()}


def _resolve_folder(run_id: str, folder_param: str) -> tuple[str | None, str | None]:
    try:
        folder = decode_folder_id(folder_param)
    except ValueError:
        return None, "invalid folder_id"
    record = get_folder_record(run_id, folder)
    if not record or not folder_matches(folder_param, folder):
        return None, "folder execution not found or expired"
    return folder, None


def _create_run(event: dict[str, Any]) -> dict[str, Any]:
    request_id = _request_id()
    try:
        request = parse_run_request(_parse_body(event))
        authorize_create_run(event, trigger_id=request.trigger_id, action=request.action)
    except ApiAuthorizationError as error:
        return _error_response(403, str(error), request_id=request_id)
    except (RunRequestValidationError, ValueError, json.JSONDecodeError) as error:
        return _error_response(400, str(error), request_id=request_id)
    try:
        run_id, created = start_run_from_request(request)
    except IdempotencyConflictError as error:
        return _error_response(409, str(error), request_id=request_id)
    except OrchestrationError as error:
        logger.warning(
            "failed to start run for request %s: %s",
            request_id,
            error.__cause__ or error,
        )
        return _error_response(502, "orchestration failed", request_id=request_id)
    return _response(202, {"run_id": run_id, "created": created})


def _authorize_run_view(event: dict[str, Any], record: dict[str, Any]) -> CallerPolicy:
    """Check access to the run and folder rows. The manifest and artifact routes never use this check."""
    trigger_id, action = str(record.get("trigger_id") or ""), str(record.get("action") or "")
    if action in MUTATION_ACTIONS:
        return authorize_mutation_history(event, trigger_id=trigger_id)
    return authorize_read_run(event, trigger_id=trigger_id, action=action)


def _get_run(event: dict[str, Any]) -> dict[str, Any]:
    run_id = _path_params(event).get("run_id", "")
    if not _RUN_ID.fullmatch(run_id):
        return _error_response(400, "invalid run_id")
    record = get_run(run_id)
    if not record:
        return _error_response(404, "run not found or expired")
    try:
        _authorize_run_view(event, record)
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    return _response(200, _run_response_record(record))


def _list_runs(event: dict[str, Any]) -> dict[str, Any]:
    params = _query_params(event)
    trigger_id = params.get("trigger_id", "").strip() or None
    try:
        policy, trigger_ids = authorize_list_runs(event, trigger_id=trigger_id)
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    try:
        limit = int(params.get("limit", "25"))
    except ValueError:
        return _error_response(400, "limit must be an integer")
    try:
        items, cursor = list_runs_authorized(
            trigger_ids,
            actions=policy.actions | MUTATION_ACTIONS if policy.reads_mutation_history else policy.actions,
            repo_filter=params.get("repo"),
            limit=limit,
            cursor=params.get("cursor"),
        )
    except RunRegistryQueryError as error:
        return _error_response(400, str(error))
    body: dict[str, Any] = {"runs": [_run_response_record(item) for item in items]}
    if policy.reads_mutation_history:
        # Without this, a reader could take a list that leaves these runs out for a list that has none.
        body["mutation_history"] = True
    if cursor:
        body["cursor"] = cursor
    return _response(200, body)


def _admin_page_params(event: dict[str, Any]) -> tuple[int, str | None]:
    params = _query_params(event)
    try:
        limit = int(params.get("limit", "25"))
    except ValueError as error:
        raise ValueError("limit must be an integer") from error
    return limit, params.get("cursor")


def _admin_list_response(
    key: str,
    items: list[dict[str, Any]],
    cursor: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {key: items}
    if cursor:
        body["cursor"] = cursor
    return _response(200, body)


def _admin_page(
    event: dict[str, Any],
    reader: Callable[..., tuple[list[dict[str, Any]], str | None]],
    error_type: type[ValueError],
) -> tuple[list[dict[str, Any]], str | None] | dict[str, Any]:
    """Read one page for an admin caller. Returns (items, cursor), or the refusal response."""
    try:
        authorize_admin_read(event)
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    try:
        limit, cursor = _admin_page_params(event)
    except ValueError as error:
        return _error_response(400, str(error))
    try:
        return reader(limit=limit, cursor=cursor)
    except error_type as error:
        return _error_response(400, str(error))


def _list_repos(event: dict[str, Any]) -> dict[str, Any]:
    page = _admin_page(event, list_repo_registrations, AdminCursorError)
    return page if isinstance(page, dict) else _admin_list_response("repos", *page)


def _list_accounts(event: dict[str, Any]) -> dict[str, Any]:
    page = _admin_page(event, list_account_targets, AdminCursorError)
    return page if isinstance(page, dict) else _admin_list_response("accounts", *page)


def _list_locks(event: dict[str, Any]) -> dict[str, Any]:
    page = _admin_page(event, list_active_locks, AdminCursorError)
    return page if isinstance(page, dict) else _admin_list_response("locks", *page)


def _get_gates(event: dict[str, Any]) -> dict[str, Any]:
    page = _admin_page(event, list_folder_gate_projections, RunRegistryQueryError)
    if isinstance(page, dict):
        return page
    folders, next_cursor = page
    # Apply enablement moved from an install-level flag to per-account
    # AccountAlias.enable_apply; the admin ledger reports the scope instead
    # of a single global boolean.
    body: dict[str, Any] = {
        "enable_apply": False,
        "enable_apply_scope": "per-account",
        "folders": folders,
        "folders_source": "latest-run-observation",
    }
    if next_cursor:
        body["cursor"] = next_cursor
    return _response(200, body)


def _list_folders(event: dict[str, Any]) -> dict[str, Any]:
    run_id = _path_params(event).get("run_id", "")
    if not _RUN_ID.fullmatch(run_id):
        return _error_response(400, "invalid run_id")
    record = get_run(run_id)
    if not record:
        return _error_response(404, "run not found or expired")
    try:
        policy = _authorize_run_view(event, record)
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    include_text = "text" in policy.artifact_classes
    try:
        folders = _folder_response_rows(list_folder_records(run_id), include_plan_text=include_text)
    except ValueError as error:
        return _error_response(500, str(error))
    if record.get("action") in MUTATION_ACTIONS:
        folders = [mutation_folder(row, include_addresses=include_text) for row in folders]
    return _response(200, {"folders": folders})


def _manifest_error(
    manifest: dict[str, Any],
    run_record: dict[str, Any],
    record: dict[str, Any],
    run_id: str,
    folder: str,
    execution_id: str,
    layout: RunArtifactLayout,
) -> dict[str, Any] | None:
    """Check a stored manifest against its run and folder rows. Returns the refusal, or None."""
    try:
        if manifest.get("pr_number") != layout.pr_number or manifest.get("pointer_type") != layout.pointer_type:
            return _error_response(404, "manifest invalid")
        validate_manifest_schema(
            manifest, execution_id=execution_id, pr_number=layout.pr_number, pointer_type=layout.pointer_type,
        )
        validate_manifest_binding(
            manifest,
            run_id=run_id,
            repo_name=str(run_record.get("repo_name") or ""),
            commit_hash=str(run_record.get("commit_hash") or ""),
            account_id=str(record.get("account_id") or ""),
            folder=folder,
            action=str(run_record.get("action") or ""),
            attempt=int(record.get("attempt") or 0),
        )
    except (ValueError, TypeError):
        return _error_response(404, "manifest invalid")
    stored_digest = record.get("manifest_sha256")
    if not isinstance(stored_digest, str) or stored_digest != manifest.get("manifest_sha256"):
        return _error_response(404, "manifest digest mismatch")
    return None


def _object_error(
    entry: dict[str, Any],
    head: dict[str, Any] | None,
    read_body: Callable[[], bytes | None],
) -> dict[str, Any] | None:
    """Check a stored object against its manifest entry. Returns the refusal, or None.

    ``read_body`` is called last, so a binary plan with another size or type is
    not downloaded.
    """
    if head is None:
        return _error_response(404, "artifact missing")
    manifest_size = entry.get("size")
    manifest_checksum = entry.get("checksum")
    manifest_content_type = entry.get("content_type")
    if isinstance(manifest_size, int) and int(head["content_length"]) != manifest_size:
        return _error_response(404, "artifact metadata mismatch")
    if isinstance(manifest_content_type, str) and head.get("content_type"):
        head_type = str(head["content_type"]).split(";", 1)[0]
        if head_type != manifest_content_type.split(";", 1)[0]:
            return _error_response(404, "artifact metadata mismatch")
    if isinstance(manifest_checksum, str) and manifest_checksum:
        body = read_body()
        if body is None:
            return _error_response(404, "artifact missing")
        if hashlib.sha256(body).hexdigest() != manifest_checksum:
            return _error_response(404, "artifact checksum mismatch")
    return None


def _json_object(raw: bytes) -> dict[str, Any]:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("JSON sidecar must be an object")
    return payload


def _get_manifest(event: dict[str, Any]) -> dict[str, Any]:
    params = _path_params(event)
    run_id, folder_param = params.get("run_id", ""), params.get("folder", "")
    if not _RUN_ID.fullmatch(run_id):
        return _error_response(400, "invalid run_id")
    run_record = get_run(run_id)
    if not run_record:
        return _error_response(404, "run not found or expired")
    try:
        policy = authorize_read_run(event, trigger_id=str(run_record.get("trigger_id") or ""), action=str(run_record.get("action") or ""))
        authorize_artifact_read(policy, artifact_class="manifest", run_action=str(run_record.get("action") or ""))
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    folder, error = _resolve_folder(run_id, folder_param)
    if error:
        return _error_response(400, error)
    assert folder is not None
    record = get_folder_record(run_id, folder)
    if not record:
        return _error_response(404, "folder execution not found or expired")
    manifest_uri = record.get("manifest_s3_uri")
    execution_id = record.get("execution_id")
    if not isinstance(manifest_uri, str) or not isinstance(execution_id, str):
        return _error_response(404, "manifest not available")
    tmp_bucket = os.environ["TMP_BUCKET_NAME"]
    layout = _artifact_layout(run_record, run_id, folder)
    if manifest_uri != f"s3://{tmp_bucket}/{layout.folder_keys.manifest_json}":
        return _error_response(404, "manifest not available")
    manifest = get_bounded_json(tmp_bucket, layout.folder_keys.manifest_json, MAX_MANIFEST_BYTES)
    if manifest is None:
        return _error_response(404, "manifest object missing")
    refusal = _manifest_error(manifest, run_record, record, run_id, folder, execution_id, layout)
    if refusal is not None:
        return refusal
    # The checks above cover the stored manifest. Only this answer is changed, so its digest stays the stored one.
    answer = _hide_stored_secrets(manifest)
    if "text" not in policy.artifact_classes and answer.get("failure_reason"):
        answer["failure_reason"] = _reason_without_output(answer["failure_reason"])
    return _response(200, answer)


def _plan_view(text: str, first_line: int, expires_at: str) -> dict[str, Any]:
    """Answer one page of redacted plan text. The first page also has the details of each change."""
    lines = redact_plan_text(text).split("\n")
    if first_line > len(lines):
        return _error_response(400, "line is past the end of the plan")
    page: list[str] = []
    size = 0
    for line in lines[first_line - 1:]:
        encoded = line.encode("utf-8")
        if size + len(encoded) + 1 > _MAX_INLINE_BYTES:
            if page:
                break
            line = encoded[: _MAX_INLINE_BYTES - 64].decode("utf-8", errors="ignore") + " ... (line cut)"
            encoded = line.encode("utf-8")
        page.append(line)
        size += len(encoded) + 1
    body: dict[str, Any] = {
        "view": "plan",
        "artifact": _PLAN_TEXT,
        "expires_at": expires_at,
        "text": "\n".join(page),
        "first_line": first_line,
    }
    if first_line + len(page) <= len(lines):
        body["next_line"] = first_line + len(page)
    if first_line == 1:
        counts = parse_plan_summary(text).registry_fields().get("plan_counts")
        if counts is not None:
            body["plan_counts"] = counts
        details = parse_plan_details(text)
        if details.changes is not None:
            body["changes"] = details.changes
        if details.omitted:
            body["changes_omitted"] = details.omitted
    return _response(200, body)


def _get_artifact(event: dict[str, Any]) -> dict[str, Any]:
    params = _path_params(event)
    query = _query_params(event)
    run_id, folder_param = params.get("run_id", ""), params.get("folder", "")
    name = query.get("name", "").strip()
    first_line = query.get("line", "1")
    plan_view = "view" in query
    if plan_view:
        if query["view"] != "plan" or name or not _LINE_NUMBER.fullmatch(first_line):
            return _error_response(400, "view must be plan, without a name, and line must be a positive integer")
        name = _PLAN_TEXT
    if not _RUN_ID.fullmatch(run_id) or not (plan_view or validate_manifest_entry_name(name)):
        return _error_response(400, "invalid run_id, folder, or artifact name")
    run_record = get_run(run_id)
    if not run_record:
        return _error_response(404, "run not found or expired")
    try:
        policy = authorize_read_run(event, trigger_id=str(run_record.get("trigger_id") or ""), action=str(run_record.get("action") or ""))
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    folder, error = _resolve_folder(run_id, folder_param)
    if error:
        return _error_response(400, error)
    assert folder is not None
    record = get_folder_record(run_id, folder)
    if not record:
        return _error_response(404, "folder execution not found or expired")
    execution_id = record.get("execution_id")
    if not isinstance(execution_id, str):
        return _error_response(404, "manifest not available")
    tmp_bucket = os.environ["TMP_BUCKET_NAME"]
    done_bucket = os.environ["DONE_BUCKET_NAME"]
    layout = _artifact_layout(run_record, run_id, folder)
    manifest = get_bounded_json(tmp_bucket, layout.folder_keys.manifest_json, MAX_MANIFEST_BYTES)
    if not manifest:
        return _error_response(404, "manifest missing")
    refusal = _manifest_error(manifest, run_record, record, run_id, folder, execution_id, layout)
    if refusal is not None:
        return refusal
    entries = manifest.get("entries") or []
    match = next((entry for entry in entries if isinstance(entry, dict) and entry.get("name") == name), None)
    if not match:
        return _error_response(404, "artifact not in manifest")
    uri = str(match.get("s3_uri") or "")
    if not _authorized_entry_uri(
        name=name,
        uri=uri,
        tmp_bucket=tmp_bucket,
        done_bucket=done_bucket,
        execution_id=execution_id,
        keys=layout.folder_keys,
    ):
        return _error_response(404, "artifact not available")
    if _artifact_expired(str(match.get("expires_at") or "") or None):
        return _error_response(410, "artifact expired")
    content_type = str(match.get("content_type") or "application/octet-stream")
    if name == "plan.tfplan":
        try:
            authorize_artifact_read(
                policy,
                artifact_class="binary_plan",
                binary_plan=True,
                run_action=str(run_record.get("action") or ""),
            )
            art_bucket, art_key = _s3_parts(uri)
            refusal = _object_error(
                match,
                head_object(art_bucket, art_key),
                lambda: get_object_bytes(art_bucket, art_key, MAX_BINARY_PLAN_BYTES),
            )
            if refusal is not None:
                return refusal
            manifest_content_type = match.get("content_type")
            ttl = _presign_ttl(str(match.get("expires_at") or "") or None)
            if ttl <= 0:
                return _error_response(410, "artifact expired")
            url = presign_get(art_bucket, art_key, ttl)
            return _response(
                200,
                {
                    "download_url": url,
                    "expires_in": ttl,
                    "content_type": manifest_content_type if isinstance(manifest_content_type, str) else content_type,
                },
            )
        except ApiAuthorizationError as error:
            return _error_response(403, str(error))
        except ValueError:
            return _error_response(400, "invalid artifact uri")
    artifact_class = "json" if name.endswith(".json") else "text"
    try:
        authorize_artifact_read(policy, artifact_class=artifact_class, run_action=str(run_record.get("action") or ""))
    except ApiAuthorizationError as error:
        return _error_response(403, str(error))
    if content_type not in ALLOWED_ARTIFACT_CONTENT_TYPES and artifact_class != "json":
        return _error_response(403, "artifact type not exposed via inline read")
    try:
        art_bucket, art_key = _s3_parts(uri)
    except ValueError:
        return _error_response(400, "invalid artifact uri")
    is_json = artifact_class == "json"
    stored = read_bounded(
        art_bucket,
        art_key,
        MAX_ARTIFACT_BYTES,
        label="JSON sidecar" if is_json else "artifact",
        allowed_content_types=None if is_json else ALLOWED_ARTIFACT_CONTENT_TYPES,
    )
    if stored is None:
        return _error_response(404, "artifact missing")
    raw, meta = stored
    # Malformed JSON is an error of its own, before any mismatch with the manifest.
    payload = _json_object(raw) if is_json else None
    stored_type = str(meta["content_type"] or "application/octet-stream")
    refusal = _object_error(match, {**meta, "content_type": stored_type}, lambda: raw)
    if refusal is not None:
        return refusal
    if payload is not None:
        return _response(200, payload)
    body = raw.decode("utf-8", errors="replace")
    if plan_view:
        return _plan_view(body, int(first_line), str(match["expires_at"]))
    if len(body.encode("utf-8")) > _MAX_INLINE_BYTES:
        return _error_response(413, "artifact exceeds inline bound")
    return _response(200, {"content_type": stored_type.split(";", 1)[0], "body": body})


_ROUTES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "POST /runs": _create_run,
    "GET /runs": _list_runs,
    "GET /runs/{run_id}": _get_run,
    "GET /runs/{run_id}/folders": _list_folders,
    "GET /runs/{run_id}/folders/{folder}/manifest": _get_manifest,
    "GET /runs/{run_id}/folders/{folder}/artifacts": _get_artifact,
    "GET /repos": _list_repos,
    "GET /accounts": _list_accounts,
    "GET /locks": _list_locks,
    "GET /gates": _get_gates,
}


def handler(event: dict[str, Any], _context: object) -> dict[str, Any]:
    route = _route_key(event)
    logger.info("api handler invoked", extra={"route": route})
    serve = _ROUTES.get(route)
    if serve is None:
        return _error_response(404, f"unknown route: {route}")
    try:
        return serve(event)
    except ClientError as error:
        # Without ListBucket, S3 can deny a read even when the key is missing.
        if (
            serve in (_get_manifest, _get_artifact)
            and error.operation_name in {"GetObject", "HeadObject"}
            and error.response["Error"]["Code"] == "AccessDenied"
        ):
            return _error_response(403, "Artifact unavailable. It may have expired or storage access was denied.")
        raise
