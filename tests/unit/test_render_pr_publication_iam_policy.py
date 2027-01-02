# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rendered webhook/render-pr IAM for deferred publication bundle writes."""

from __future__ import annotations

import pytest

from src.services.render.publication import publication_bundle_s3_key
from tests.unit.iam_policy_evaluator import evaluate_inline_policy
from tests.unit.test_controller_credential_access import (
    _BUCKETS,
    _FOUNDATION_KEY,
    _REGION,
    controller_policies,
)

pytest_plugins = ["tests.unit.test_controller_credential_access"]


def _kms_context(object_arn: str) -> dict:
    return {
        "kms:ViaService": f"s3.{_REGION}.amazonaws.com",
        "kms:EncryptionContext:aws:s3:arn": object_arn,
    }


def test_render_lambda_may_write_only_publication_bundle_and_report_all_pointer(
    controller_policies,
) -> None:
    policy = controller_policies["webhook"]
    bucket = _BUCKETS["tmp_bucket_arn"]
    bundle_key = publication_bundle_s3_key("org/repo", "1787000000000.abc12345")
    allowed = (
        bundle_key,
        "openci-tf/org/repo/pr-7/report-all.env",
    )
    for key in allowed:
        arn = f"{bucket}/{key}"
        assert evaluate_inline_policy(policy, action="s3:PutObject", resource=arn)
        assert evaluate_inline_policy(policy, action="s3:GetObject", resource=arn)
        assert evaluate_inline_policy(
            policy,
            action="kms:GenerateDataKey",
            resource=_FOUNDATION_KEY,
            context=_kms_context(arn),
        )

    blocked = (
        "openci-tf/org/repo/pr-7/other.env",
        "openci-tf/org/repo/1787000000000.abc12345/publication/other.json",
        "openci-tf/org/repo/1787000000000.abc12345/github-deliver.json",
    )
    for key in blocked:
        arn = f"{bucket}/{key}"
        assert not evaluate_inline_policy(policy, action="s3:PutObject", resource=arn)
        assert not evaluate_inline_policy(
            policy,
            action="kms:GenerateDataKey",
            resource=_FOUNDATION_KEY,
            context=_kms_context(arn),
        )