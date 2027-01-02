# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
locals {
  github_pr_delivery_deliver_retry = [{
    ErrorEquals = [
      "Lambda.ServiceException",
      "Lambda.AWSLambdaException",
      "Lambda.SdkClientException",
      "Lambda.TooManyRequestsException",
      "GitHubCallError",
    ]
    IntervalSeconds = 2
    MaxAttempts     = 5
    BackoffRate     = 2.0
  }]
}

resource "aws_cloudwatch_log_group" "github_pr_delivery_step_function" {
  name              = "/aws/vendedlogs/states/${local.github_pr_delivery_machine_name}"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_sfn_state_machine" "github_pr_delivery" {
  name     = local.github_pr_delivery_machine_name
  role_arn = aws_iam_role.stepfunction_github_delivery.arn
  definition = jsonencode({
    StartAt = "DeliverGithubPR"
    States = {
      DeliverGithubPR = {
        Type     = "Task"
        Resource = local.lambda_arns["render-pr"]
        Parameters = {
          publish_pending_github_pr = true
          "run_id.$"                = "$.run_id"
          "webhook_info.$"          = "$.webhook_info"
          "settings.$"              = "$.settings"
          "action.$"                = "$.action"
          "notification_target.$"   = "$.notification_target"
          "execution_arn.$"         = "$$.Execution.Id"
        }
        Retry = local.github_pr_delivery_deliver_retry
        End   = true
      }
    }
  })

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.github_pr_delivery_step_function.arn}:*"
    level                  = "ERROR"
    include_execution_data = false
  }
  tags = merge(var.tags, { Name = local.github_pr_delivery_machine_name })
}

resource "aws_iam_role" "stepfunction_github_delivery" {
  name = "${var.project_name}-stepfunction-github-delivery-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "states.amazonaws.com" }
    }]
  })
  tags = var.tags
}

resource "aws_iam_role_policy" "stepfunction_github_delivery" {
  name = "${var.project_name}-stepfunction-github-delivery-policy"
  role = aws_iam_role.stepfunction_github_delivery.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["lambda:InvokeFunction"], Resource = local.lambda_arns["render-pr"] },
      { Effect = "Allow", Action = ["logs:CreateLogDelivery", "logs:GetLogDelivery", "logs:UpdateLogDelivery", "logs:DeleteLogDelivery", "logs:ListLogDeliveries", "logs:PutResourcePolicy", "logs:DescribeResourcePolicies", "logs:DescribeLogGroups"], Resource = "*" },
    ]
  })
}