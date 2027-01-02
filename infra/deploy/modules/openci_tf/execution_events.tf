# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
resource "aws_cloudwatch_event_rule" "read_outer_execution_failures" {
  for_each    = aws_sfn_state_machine.read_outer
  name        = "${var.project_name}-${local.read_outer_machine_suffix[each.key]}-execution-failures"
  description = "Finalize registry runs after uncatchable ${each.key} Step Functions failures"

  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      status          = ["FAILED", "TIMED_OUT", "ABORTED"]
      stateMachineArn = [each.value.arn]
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_rule" "intent_request_execution_failures" {
  for_each    = aws_sfn_state_machine.intent_request
  name        = "${var.project_name}-${local.intent_request_machine_suffix[each.key]}-execution-failures"
  description = "Finalize registry runs after uncatchable ${each.key} intent-request Step Functions failures"

  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      status          = ["FAILED", "TIMED_OUT", "ABORTED"]
      stateMachineArn = [each.value.arn]
    }
  })

  tags = var.tags
}

resource "aws_cloudwatch_event_target" "read_outer_failure_finalizer" {
  for_each = aws_cloudwatch_event_rule.read_outer_execution_failures
  rule     = each.value.name
  arn      = aws_lambda_function.functions["finalize-run"].arn

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}

resource "aws_cloudwatch_event_target" "intent_request_failure_finalizer" {
  for_each = aws_cloudwatch_event_rule.intent_request_execution_failures
  rule     = each.value.name
  arn      = aws_lambda_function.functions["finalize-run"].arn

  retry_policy {
    maximum_event_age_in_seconds = 3600
    maximum_retry_attempts       = 10
  }
}

resource "aws_lambda_permission" "allow_read_outer_failure_events" {
  for_each      = aws_cloudwatch_event_rule.read_outer_execution_failures
  statement_id  = "AllowReadOuterFailure-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.functions["finalize-run"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}

resource "aws_lambda_permission" "allow_intent_request_failure_events" {
  for_each      = aws_cloudwatch_event_rule.intent_request_execution_failures
  statement_id  = "AllowIntentRequestFailure-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.functions["finalize-run"].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}