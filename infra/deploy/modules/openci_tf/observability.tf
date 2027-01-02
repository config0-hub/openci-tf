# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
resource "aws_sqs_queue" "webhook_dlq" {
  name = "${var.project_name}-webhook-dlq"
  tags = var.tags
}

resource "aws_sns_topic" "alarms" {
  name = "${var.project_name}-alarms"
  tags = var.tags
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  for_each            = local.lambdas
  alarm_name          = "${var.project_name}-${each.key}-errors"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  dimensions          = { FunctionName = aws_lambda_function.functions[each.key].function_name }
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "webhook_dlq" {
  alarm_name          = "${var.project_name}-webhook-dlq-messages"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  dimensions          = { QueueName = aws_sqs_queue.webhook_dlq.name }
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "read_outer_state_machine_failures" {
  for_each            = aws_sfn_state_machine.read_outer
  alarm_name          = "${var.project_name}-${local.read_outer_machine_suffix[each.key]}-execution-failures"
  namespace           = "AWS/States"
  metric_name         = "ExecutionsFailed"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  dimensions          = { StateMachineArn = each.value.arn }
  alarm_actions       = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_dashboard" "openci_tf" {
  dashboard_name = var.project_name
  dashboard_body = jsonencode({
    widgets = [
      for action, machine in aws_sfn_state_machine.read_outer : {
        type = "metric"
        properties = {
          title   = "Read lane ${action} runs"
          view    = "timeSeries"
          region  = data.aws_region.current.name
          metrics = [["AWS/States", "ExecutionsStarted", "StateMachineArn", machine.arn]]
        }
      }
    ]
  })
}
