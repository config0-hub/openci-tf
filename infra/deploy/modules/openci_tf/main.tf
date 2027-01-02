# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account_id                    = data.aws_caller_identity.current.account_id
  region                        = data.aws_region.current.name
  engine_codebuild_project_name = var.engine_codebuild_project_name != "" ? var.engine_codebuild_project_name : "${var.project_name}-worker"
  foundation_kms_context = {
    StringLike = {
      "kms:EncryptionContext:aws:s3:arn" = [
        "${var.tmp_bucket_arn}/*",
        "${var.done_bucket_arn}/*",
      ]
    }
  }
  foundation_kms_via_s3 = {
    StringEquals = {
      "kms:ViaService" = "s3.${local.region}.amazonaws.com"
    }
  }
  publication_bundle_tmp_object = "${var.tmp_bucket_arn}/openci-tf/*/*/publication/github-deliver.json"
  report_all_pointer_tmp_object = "${var.tmp_bucket_arn}/openci-tf/*/pr-*/report-all.env"
  deferred_publication_tmp_writes = [
    local.report_all_pointer_tmp_object,
    local.publication_bundle_tmp_object,
  ]
  deferred_publication_kms_context = {
    StringLike = {
      "kms:EncryptionContext:aws:s3:arn" = local.deferred_publication_tmp_writes
    }
  }

  # Constructed ARNs to break the circular dependency between Lambdas and Step Function.
  # Lambda env vars/IAM need the Step Function ARN, and the Step Function definition/IAM
  # needs Lambda ARNs. By constructing both from predictable naming, neither terraform
  # resource depends on the other's attributes.
  apply_step_function_arn   = "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-apply"
  destroy_step_function_arn = "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-destroy"

  # Legacy alias: first read-lane machine for callers that still read STEP_FUNCTION_ARN.
  step_function_arn = local.read_outer_step_function_arns["plan"]

  lambda_arns = {
    for name, _ in local.lambdas :
    name => "arn:aws:lambda:${local.region}:${local.account_id}:function:${var.project_name}-${name}"
  }
}
