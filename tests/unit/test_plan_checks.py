# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
from __future__ import annotations

import json
from typing import Any

import pytest

from src.domain.engine.checks import (
    MAX_CHECKS_BYTES,
    MAX_CHECKS_JSON_BYTES,
    blocks_mutation,
    build_plan_checks,
    parse_plan_checks,
)

_METADATA = {
    "repo": "org/repo",
    "run_id": "trigger-1-42-dabc123456",
    "pinned_sha": "a" * 40,
    "account_id": "998038917735",
    "folder": "infra/app",
    "action": "plan",
    "opentofu_runtime": "tofu:1.10.6",
    "sha256": "b" * 64,
    "plan_s3_uri": "s3://tmp/private",
}
_RULES = {"rules_commit": "c" * 40, "rules_tree": "d" * 40}
_WARN = {"name": "bucket-owner", "status": "warn", "message": "Set the Owner tag.", "resource": "aws_s3_bucket.logs"}
_DENY = {"name": "bucket-delete", "status": "deny", "message": "Do not delete the log bucket."}


def _output(value: object) -> bytes:
    expression = {"value": value, "text": "data.openci.checks", "location": {"row": 1, "col": 1}}
    return json.dumps({"result": [{"expressions": [expression]}]}).encode()


def test_mixed_findings_bind_only_to_saved_plan_and_pinned_rules() -> None:
    body = build_plan_checks(_output([_WARN, _DENY]), metadata=_METADATA, **_RULES)
    assert body == build_plan_checks(_output([_DENY, _WARN]), metadata=_METADATA, **_RULES)
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert checks == [{**item, "kind": "opa", "rules_commit": _RULES["rules_commit"]} for item in (_DENY, _WARN)]
    assert blocks_mutation(checks)
    assert json.loads(body) == {
        **{key: _METADATA[key] for key in ("repo", "run_id", "pinned_sha", "account_id", "folder", "action")},
        "tf_runtime": _METADATA["opentofu_runtime"],
        "plan_sha256": _METADATA["sha256"],
        **_RULES,
        "checks": checks,
    }


@pytest.mark.parametrize(("findings", "status"), [([], "pass"), ([_WARN], "warn")])
def test_explicit_empty_collection_and_warnings_allow_mutation(findings: list[dict[str, str]], status: str) -> None:
    metadata = {**_METADATA, "action": "plan_destroy", "opentofu_runtime": "terraform:1.12.2"}
    body = build_plan_checks(_output(findings), metadata=metadata, **_RULES)
    checks = parse_plan_checks(body, metadata=metadata, **_RULES)
    assert [item["status"] for item in checks] == [status]
    assert not blocks_mutation(checks)


@pytest.mark.parametrize("address", [
    'aws_iam_user.u["alice@example.com"]',
    'aws_iam_role_policy_attachment.this["arn:aws:iam::aws:policy/ReadOnlyAccess"]',
    'aws_s3_bucket.b["my bucket"]',
    r'module.team["a\"b"].aws_iam_user.u["alice"]',
])
def test_quoted_resource_keys_preserve_nonblocking_warnings(address: str) -> None:
    body = build_plan_checks(_output([{**_WARN, "resource": address}]), metadata=_METADATA, **_RULES)
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert [(item["status"], item["resource"]) for item in checks] == [("warn", address)]
    assert not blocks_mutation(checks)


@pytest.mark.parametrize("output", [
    None,
    b'{}',
    b'{"result":[]}',
    b'{"result":[{"expressions":[{"value":[1],"value":[]}]}]}',
    b'{"errors":["SENSITIVE_SENTINEL"],"result":[{"expressions":[{"value":[]}]}]}',
    _output(None),
    _output({}),
    _output([{**_WARN, "status": "pass"}]),
    _output([{**_WARN, "name": "  "}]),
    _output([{**_WARN, "message": ""}]),
    _output([{**_WARN, "message": "password=SENSITIVE_SENTINEL"}]),
    _output([{**_WARN, "resource": "SENSITIVE_SENTINEL"}]),
    _output([_WARN, {**_WARN, "resource": 'aws_iam_user.u["token: SENSITIVE_SENTINEL"]'}]),
    _output([{**_WARN, "resource": 'aws_iam_user.u["tab\there"]'}]),
    _output([{**_WARN, "resource": 'aws_iam_user.u["unescaped"quote"]'}]),
    _output([{**_WARN, "resource": 'aws_iam_user.u["' + 'x' * MAX_CHECKS_BYTES + '"]'}]),
    _output([{**_WARN, "rules_commit": _RULES["rules_commit"]}]),
    _output([{**_WARN, "kind": "opa"}]),
    _output([{**_WARN, "value": "SENSITIVE_SENTINEL"}]),
])
def test_invalid_or_undefined_decision_becomes_one_private_blocking_error(output: bytes | None) -> None:
    body = build_plan_checks(output, metadata=_METADATA, **_RULES)
    assert b"SENSITIVE_SENTINEL" not in body
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert [item["status"] for item in checks] == ["error"]
    assert blocks_mutation(checks)


@pytest.mark.parametrize("finding", [_WARN, _DENY])
@pytest.mark.parametrize("character", ["{", "}", "=", "`"])
def test_rule_authors_cannot_use_private_punctuation(finding: dict[str, str], character: str) -> None:
    output = _output([{**finding, "message": f"unexpected {character} token"}])
    body = build_plan_checks(output, metadata=_METADATA, **_RULES)
    check, = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert check["status"] == "error"
    assert check["message"] == "Could not evaluate the saved plan against the rules."


@pytest.mark.parametrize(("detail", "expected"), [
    ("unexpected } token", "unexpected closing brace"),
    ("unexpected { token", "unexpected opening brace"),
    ("unexpected = token", "unexpected equals sign"),
    ("`if` keyword is required before rule body", "if keyword is required before rule body"),
    ("`contains` keyword is required for partial set rules", "contains keyword is required for partial set rules"),
])
def test_opa_diagnostic_uses_public_text_and_keeps_the_rule_location(detail: str, expected: str) -> None:
    staged = "/tmp/checks/rules/0.rego"
    error = {"code": "rego_parse_error", "message": detail, "location": {"file": staged, "row": 9}}
    body = build_plan_checks(json.dumps({"errors": [error]}).encode(), metadata=_METADATA, **_RULES,
                             opa_failed=True, rule_paths={staged: "fixes-t4-broken.rego"})
    check, = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert check["status"] == "error"
    assert check["message"] == f".openci_tf/rules/fixes-t4-broken.rego:9: {expected}"
    envelope = json.loads(body)
    envelope["checks"][0]["message"] = f".openci_tf/rules/fixes-t4-broken.rego:9: {detail}"
    with pytest.raises(ValueError, match="invalid generated OPA decision"):
        parse_plan_checks(json.dumps(envelope).encode(), metadata=_METADATA, **_RULES)


@pytest.mark.parametrize("detail", [
    "password=PRIVATE", "Bearer PRIVATE_TOKEN", "ghp_" + "a" * 36, "https://bucket.example/key?X-Amz-Signature=PRIVATE",
    "unexpected " + "x" * MAX_CHECKS_BYTES,
])
def test_rule_error_keeps_location_without_private_or_unbounded_diagnostics(detail: str) -> None:
    staged = "/tmp/checks/rules/0.rego"
    error = {"code": "rego_parse_error", "message": detail, "location": {"file": staged, "row": 7},
             "details": {"line": "PRIVATE_SOURCE"}}
    raw = json.dumps({"errors": [error, {**error, "message": "PRIVATE_SECOND"}]}).encode()
    body = build_plan_checks(raw, metadata=_METADATA, **_RULES, opa_failed=True, rule_paths={staged: "bad.rego"})
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert blocks_mutation(checks) and checks[0]["status"] == "error"
    assert checks[0]["message"].startswith(".openci_tf/rules/bad.rego:7: ")
    assert detail.encode() not in body and b"PRIVATE" not in body and staged.encode() not in body


@pytest.mark.parametrize("raw", [
    _output([]), b'{"errors":[null]}', b'{"errors":[{"location":null}]}',
    b'{"errors":[{"code":"rego_parse_error","message":"PRIVATE","location":{"file":"/other/0.rego","row":2}}]}',
])
def test_failed_pipeline_never_accepts_a_decision_or_an_unmapped_file(raw: bytes) -> None:
    body = build_plan_checks(raw, metadata=_METADATA, **_RULES, opa_failed=True, rule_paths={"/rules/0.rego": "a.rego"})
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert blocks_mutation(checks) and checks[0]["status"] == "error"
    assert b"PRIVATE" not in body and b"a.rego" not in body


def test_limits_replace_the_whole_result_and_reject_oversized_artifacts() -> None:
    findings = [_WARN] * 30 + [_DENY]
    body = build_plan_checks(_output(findings), metadata=_METADATA, **_RULES)
    checks = parse_plan_checks(body, metadata=_METADATA, **_RULES)
    assert [item["status"] for item in checks] == ["error"]
    assert "size" in checks[0]["message"]
    assert len(body) <= MAX_CHECKS_JSON_BYTES
    assert len(json.dumps(checks).encode()) <= MAX_CHECKS_BYTES
    with pytest.raises(ValueError, match="size limit"):
        parse_plan_checks(body.ljust(MAX_CHECKS_JSON_BYTES + 1), metadata=_METADATA, **_RULES)
    enlarged = {**json.loads(body), "checks": [{**checks[0], "message": "a" * MAX_CHECKS_BYTES}]}
    with pytest.raises(ValueError, match="bounded check list"):
        parse_plan_checks(json.dumps(enlarged).encode(), metadata=_METADATA, **_RULES)


def test_envelope_overflow_preserves_binding_and_blocks() -> None:
    metadata = {**_METADATA, "folder": "a" * 3900}
    output = _output([{**_WARN, "message": "x" * 3800}])
    body = build_plan_checks(output, metadata=metadata, **_RULES)
    assert len(body) <= MAX_CHECKS_JSON_BYTES
    checks = parse_plan_checks(body, metadata=metadata, **_RULES)
    assert [item["status"] for item in checks] == ["error"]
    assert "size" in checks[0]["message"]


def test_artifact_cannot_substitute_another_plan_or_rules_revision() -> None:
    body = build_plan_checks(_output([]), metadata=_METADATA, **_RULES)
    for replacement in ({"sha256": "f" * 64}, {"folder": "infra/other"}, {"action": "report"}):
        with pytest.raises(ValueError, match="binding mismatch"):
            parse_plan_checks(body, metadata={**_METADATA, **replacement}, **_RULES)
    with pytest.raises(ValueError, match="binding mismatch"):
        parse_plan_checks(body, metadata=_METADATA, rules_commit=_RULES["rules_commit"], rules_tree="e" * 40)
    with pytest.raises(ValueError, match="Git ID"):
        build_plan_checks(_output([]), metadata=_METADATA, rules_commit="short", rules_tree=_RULES["rules_tree"])


@pytest.mark.parametrize("change", [
    {"rules_commit": None}, {"kind": "other"}, {"status": "ok"}, {"status": "pass"}, {"folder": "other"},
])
def test_reader_rejects_invalid_stored_results(change: dict[str, Any]) -> None:
    envelope = json.loads(build_plan_checks(_output([_DENY]), metadata=_METADATA, **_RULES))
    envelope["checks"][0].update(change)
    with pytest.raises(ValueError):
        parse_plan_checks(json.dumps(envelope).encode(), metadata=_METADATA, **_RULES)
