# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
locals {
  # Intent-request machines never call RenderPR on the happy path; only RenderPipelineFailure
  # reaches RouteAfterRender. Drop orphan terminals that read/mutation graphs own.
  intent_request_terminal_states = {
    for name, state in local.outer_github_delivery_terminal_states :
    name => state
    if !contains(["RenderPR", "FinalizeAfterRenderFailure", "RenderPRFailed"], name)
  }
}

resource "aws_cloudwatch_log_group" "read_outer_step_function" {
  for_each          = local.read_outer_machine_suffix
  name              = "/aws/vendedlogs/states/${var.project_name}-${each.value}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_sfn_state_machine" "read_outer" {
  for_each = local.read_outer_machine_suffix

  name     = "${var.project_name}-${each.value}"
  role_arn = aws_iam_role.stepfunction.arn
  definition = jsonencode({
    StartAt = "ValidateAndResolve"
    States = merge(
      local.read_outer_workflow_states,
      local.outer_github_delivery_terminal_states,
    )
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.read_outer_step_function[each.key].arn}:*"
    level                  = "ERROR"
    include_execution_data = true
  }
  tags = merge(var.tags, { Name = "${var.project_name}-${each.value}" })
}

resource "aws_cloudwatch_log_group" "intent_request_step_function" {
  for_each          = local.intent_request_machine_suffix
  name              = "/aws/vendedlogs/states/${var.project_name}-${each.value}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_sfn_state_machine" "intent_request" {
  for_each = local.intent_request_machine_suffix

  name     = "${var.project_name}-${each.value}"
  role_arn = aws_iam_role.stepfunction.arn
  definition = jsonencode({
    StartAt = "CreateIntent"
    States = merge(
      local.intent_request_workflow_states,
      local.intent_request_terminal_states,
    )
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.intent_request_step_function[each.key].arn}:*"
    level                  = "ERROR"
    include_execution_data = true
  }
  tags = merge(var.tags, { Name = "${var.project_name}-${each.value}" })
}