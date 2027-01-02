# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
# DynamoDB
output "settings_table_name" {
  value = aws_dynamodb_table.settings.name
}

# Step Function
output "state_machine_arn" {
  description = "Primary read-lane state machine (plan); kept for install tooling compatibility."
  value       = aws_sfn_state_machine.read_outer["plan"].arn
}

output "read_outer_state_machine_arns" {
  value = { for action, machine in aws_sfn_state_machine.read_outer : action => machine.arn }
}

output "github_pr_delivery_state_machine_arn" {
  value = aws_sfn_state_machine.github_pr_delivery.arn
}

# API Gateway
# The $default stage invoke_url ends with "/", so the join must trim it:
# "https://x.execute-api.../" + "/webhook" would register a "//webhook/<id>"
# URL, which does not match the "POST /webhook/{trigger_id}" route.
output "webhook_url" {
  description = "Base URL for webhooks: POST {url}/{trigger_id}"
  value       = "${trimsuffix(aws_apigatewayv2_stage.default.invoke_url, "/")}/webhook"
}

output "run_registry_table_name" {
  value = aws_dynamodb_table.run_registry.name
}

output "alarm_topic_arn" { value = aws_sns_topic.alarms.arn }
