# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saved-plan check evidence. Also shipped standalone to the execution engine.

Call only for checked plans. The caller supplies validated plan metadata and
independently pinned rules IDs. Rule authors must use public explanations,
never interpolate plan values. Discard suspect output rather than quote it.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_CHECKS_BYTES = 4096
MAX_CHECKS_JSON_BYTES = 8192
_GIT_ID = re.compile(r"[0-9a-f]{40}")
_FINDING_FIELDS = {"name", "status", "message", "resource"}
_CHECK_FIELDS = _FINDING_FIELDS | {"kind", "rules_commit"}
_PASS = "No policy findings."
_ERROR = "Could not evaluate the saved plan against the rules."
_OVERFLOW = "Plan check results exceed the size limit."
# Allow module paths and count/for_each addresses, not attribute values or JSON.
_ADDRESS_PART = r'[\w-]+(?:\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\])?'
_ADDRESS = re.compile(rf"{_ADDRESS_PART}(?:\.{_ADDRESS_PART})+")
_PRIVATE = re.compile(
    r"(?i)://|[={}\x60]|-----BEGIN|\bbearer\s|(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"gh[pousr]_[a-z0-9]{20,}|github_pat_|\bconfirm\s+\S+|"
    r"(?:authorization|secret|password|passwd|token|key)\s*:"
)


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate check field")
    return fields


def _decode(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError("invalid check JSON") from None
    if not isinstance(value, dict):
        raise ValueError("expected a check object")
    return value


def rules_pin(state: dict[str, Any]) -> tuple[str, str] | None:
    """Only an explicit pair of nulls means this run has no rules."""
    commit, tree = state["rules_commit"], state["rules_tree"]
    if commit is None and tree is None:
        return None
    if not all(isinstance(value, str) and _GIT_ID.fullmatch(value) for value in (commit, tree)):
        raise ValueError("invalid trusted rules pin")
    if state["action"] not in ("plan", "report", "plan_destroy"):
        raise ValueError("checks require a saved plan")
    return commit, tree


def _binding(metadata: dict[str, Any], rules_commit: str, rules_tree: str) -> dict[str, str]:
    binding = {key: metadata.get(key) for key in ("repo", "run_id", "pinned_sha", "account_id", "folder", "action")}
    binding.update(
        tf_runtime=metadata.get("opentofu_runtime"),
        plan_sha256=metadata.get("sha256"),
        rules_commit=rules_commit,
        rules_tree=rules_tree,
    )
    if not all(isinstance(value, str) and value.strip() for value in binding.values()):
        raise ValueError("missing plan check binding")
    if not all(_GIT_ID.fullmatch(binding[key]) for key in ("pinned_sha", "rules_commit", "rules_tree")):
        raise ValueError("invalid plan check Git ID")
    if not re.fullmatch(r"[0-9a-f]{64}", binding["plan_sha256"]):
        raise ValueError("invalid plan check checksum")
    if binding["action"] not in ("plan", "report", "plan_destroy"):
        raise ValueError("checks require a saved plan")
    return binding


def _validate_public_fields(item: dict[str, Any]) -> None:
    for key in ("name", "message"):
        text = item.get(key)
        if not isinstance(text, str) or not text.strip() or not text.isprintable() or _PRIVATE.search(text):
            raise ValueError("expected a public check name and explanation")
    if "resource" in item:
        address = item["resource"]
        if (
            not isinstance(address, str) or len(address) > MAX_CHECKS_BYTES or not address.isprintable()
            or not _ADDRESS.fullmatch(address) or _PRIVATE.search(address)
        ):
            raise ValueError("invalid check resource address")


def _opa_result(commit: str, status: str, message: str) -> dict[str, str]:
    return {"kind": "opa", "name": "openci.checks", "status": status, "message": message, "rules_commit": commit}


def _single_object(value: object) -> dict[str, Any]:
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ValueError("expected one OPA query result")
    return value[0]


def _opa_checks(body: bytes, commit: str) -> list[dict[str, str]]:
    output = _decode(body)
    if output.keys() != {"result"}:
        raise ValueError("expected a defined OPA decision")
    result = _single_object(output["result"])
    if result.keys() != {"expressions"}:
        raise ValueError("unexpected OPA result fields")
    expression = _single_object(result["expressions"])
    if (
        expression.keys() - {"value", "text", "location"}
        or expression.get("text", "data.openci.checks") != "data.openci.checks"
    ):
        raise ValueError("unexpected OPA expression")
    findings = expression.get("value")
    if not isinstance(findings, list):
        raise ValueError("expected an OPA finding collection")
    if not findings:
        return [_opa_result(commit, "pass", _PASS)]
    checks = []
    for finding in findings:
        if not isinstance(finding, dict) or finding.keys() - _FINDING_FIELDS:
            raise ValueError("unexpected OPA finding fields")
        if finding.get("status") not in ("warn", "deny"):
            raise ValueError("invalid OPA finding status")
        _validate_public_fields(finding)
        checks.append({**finding, "kind": "opa", "rules_commit": commit})
    return sorted(checks, key=lambda item: (item["status"], item["name"], item.get("resource", ""), item["message"]))


def build_plan_checks(
    opa_output: bytes | None, *, metadata: dict[str, Any], rules_commit: str, rules_tree: str
) -> bytes:
    """Encode checks.json. Pass None on command failure, never partial stdout."""
    binding = _binding(metadata, rules_commit, rules_tree)
    try:
        checks = _opa_checks(opa_output or b"", rules_commit)
    except ValueError:
        checks = [_opa_result(rules_commit, "error", _ERROR)]
    body = _encode({**binding, "checks": checks})
    if len(_encode(checks)) > MAX_CHECKS_BYTES or len(body) > MAX_CHECKS_JSON_BYTES:
        body = _encode({**binding, "checks": [_opa_result(rules_commit, "error", _OVERFLOW)]})
    if len(body) > MAX_CHECKS_JSON_BYTES:
        raise ValueError("plan binding exceeds checks.json size limit")
    return body


def parse_plan_checks(
    body: bytes, *, metadata: dict[str, Any], rules_commit: str, rules_tree: str
) -> list[dict[str, str]]:
    """Check the artifact against the saved plan and the trusted rules, not its own claims."""
    if len(body) > MAX_CHECKS_JSON_BYTES:
        raise ValueError("checks.json exceeds size limit")
    envelope = _decode(body)
    checks = envelope.pop("checks", None)
    if envelope != _binding(metadata, rules_commit, rules_tree):
        raise ValueError("plan check binding mismatch")
    if not isinstance(checks, list) or not checks or len(_encode(checks)) > MAX_CHECKS_BYTES:
        raise ValueError("expected a nonempty bounded check list")
    opa = []
    for check in checks:
        if not isinstance(check, dict) or check.keys() - _CHECK_FIELDS:
            raise ValueError("unexpected check fields")
        _validate_public_fields(check)
        kind = check.get("kind")
        if not isinstance(kind, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", kind):
            raise ValueError("invalid check kind")
        if check.get("status") not in ("pass", "warn", "deny", "error"):
            raise ValueError("invalid check status")
        if (kind == "opa" or "rules_commit" in check) and check.get("rules_commit") != rules_commit:
            raise ValueError("check rules commit mismatch")
        if kind == "opa":
            opa.append(check)
    if not opa:
        raise ValueError("missing OPA decision")
    # Rules can only emit warnings and denials. A generated decision replaces
    # the entire OPA collection, never an individual finding within it.
    if any(item["status"] in ("pass", "error") for item in opa):
        if opa not in (
            [_opa_result(rules_commit, "pass", _PASS)],
            [_opa_result(rules_commit, "error", _ERROR)],
            [_opa_result(rules_commit, "error", _OVERFLOW)],
        ):
            raise ValueError("invalid generated OPA decision")
    return checks


def blocks_mutation(checks: list[dict[str, str]]) -> bool:
    """Only a validated pass or warning is admissible for mutation."""
    return not checks or any(check["status"] not in ("pass", "warn") for check in checks)
