# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every artifact key of one folder, for a run-scoped and a PR-scoped run."""

from __future__ import annotations

from dataclasses import asdict

import pytest

from src.domain.engine.artifact_paths import (
    build_folder_artifact_keys,
    build_folder_artifact_keys_for_run,
)

FOLDER = {
    "repo_name": "org/repo",
    "run_id": "1786799413753.ce05146a",
    "folder_path": "infra/vpc",
}

RUN_SCOPED = {
    "prefix": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/",
    "init_out": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/init.out",
    "validate_out": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/validate.out",
    "plan_out": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/plan.out",
    "drift_json": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/drift.json",
    "checks_json": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/checks.json",
    "tfsec_json": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tfsec.json",
    "tfsec_output": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tfsec.output",
    "infracost_json": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/infracost.json",
    "infracost_output": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/infracost.output",
    "manifest_json": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/manifest.json",
    "plan_tfplan": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/plan.tfplan",
    "plan_sha256": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/plan.tfplan.sha256",
    "plan_metadata": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/plan-metadata.json",
    "destroy_plan_out": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/destroy.plan.out",
    "destroy_plan_tfplan": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/destroy.plan.tfplan",
    "destroy_plan_sha256": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/destroy.plan.tfplan.sha256",
    "destroy_plan_metadata": "openci-tf/org/repo/1786799413753.ce05146a/infra/vpc/tf/destroy-plan-metadata.json",
}

PR_SCOPED = {
    "prefix": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/",
    "init_out": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/init.out",
    "validate_out": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/validate.out",
    "plan_out": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/plan.out",
    "drift_json": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/drift.json",
    "checks_json": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/checks.json",
    "tfsec_json": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tfsec.json",
    "tfsec_output": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tfsec.output",
    "infracost_json": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/infracost.json",
    "infracost_output": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/infracost.output",
    "manifest_json": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/manifest.json",
    "plan_tfplan": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/plan.tfplan",
    "plan_sha256": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/plan.tfplan.sha256",
    "plan_metadata": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/plan-metadata.json",
    "destroy_plan_out": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/destroy.plan.out",
    "destroy_plan_tfplan": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/destroy.plan.tfplan",
    "destroy_plan_sha256": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/destroy.plan.tfplan.sha256",
    "destroy_plan_metadata": "openci-tf/org/repo/pr-17/executions/1786799413753.ce05146a/plan/infra/vpc/tf/destroy-plan-metadata.json",
}


@pytest.mark.parametrize(
    ("build", "scope", "expected"),
    [
        (build_folder_artifact_keys, {}, RUN_SCOPED),
        (build_folder_artifact_keys_for_run, {}, RUN_SCOPED),
        (
            build_folder_artifact_keys_for_run,
            {"pr_number": 17, "pointer_type": "plan"},
            PR_SCOPED,
        ),
    ],
)
def test_all_18_keys_for_both_scopes(build, scope, expected):
    keys = asdict(build(**FOLDER, **scope))

    assert len(keys) == 18
    assert keys == expected
