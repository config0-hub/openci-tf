# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
resource "aws_sfn_state_machine" "this" {
  name     = local.state_machine_name
  role_arn = aws_iam_role.sfn.arn
  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.step_function.arn}:*"
    level                  = "ERROR"
    include_execution_data = true
  }
  definition = jsonencode({
    StartAt = "ValidateAction"
    States = merge(
      {
        ValidateAction = {
          Type = "Choice"
          Choices = [for action in local.allowed_actions : {
            Variable = "$.action", StringEquals = action, Next = "PrepareAndSubmit"
          }]
          Default = "WriteFailureManifest"
        }
        PrepareAndSubmit = {
          Type       = "Task"
          Resource   = aws_lambda_function.this["prepare-and-submit"].arn
          ResultPath = "$.result"
          Catch = [
            { ErrorEquals = ["CredentialExpiredError"], ResultPath = "$.error", Next = "RouteProbeOutcome" },
            { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifest" },
          ]
          Next = "ProbeDone"
        }
        ProbeDone = {
          Type       = "Task"
          Resource   = aws_lambda_function.this["poll-done"].arn
          ResultPath = "$.probe"
          Retry      = [{ ErrorEquals = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
          Catch = [
            { ErrorEquals = ["CredentialExpiredError"], ResultPath = "$.error", Next = "RouteProbeOutcome" },
            { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifest" },
          ]
          Next = "RouteProbeOutcome"
        }
        RouteProbeOutcome = {
          Type = "Choice"
          Choices = [
            {
              And = [
                { Variable = "$.error.Error", IsPresent = true },
                { Variable = "$.error.Error", StringEquals = "CredentialExpiredError" },
                # Only preparation can restart a mutation. Polling always has a result.
                { Variable = "$.result", IsPresent = false },
                { Variable = "$.probe", IsPresent = false },
                { Variable = "$.attempt", IsPresent = true },
                { Variable = "$.attempt", NumericLessThan = 1 },
              ]
              Next = "BookkeepCredentialRetry"
            },
            {
              And = [
                { Variable = "$.error.Error", IsPresent = true },
              ]
              Next = "WriteFailureManifest"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "pending" },
                # Every path that WaitForWake reads: Catch cannot catch a missing one.
                { Variable = "$.probe.exec_id", IsPresent = true },
                { Variable = "$.probe.poll_seconds", IsPresent = true },
                { Variable = "$.probe.wake_expire_ttl", IsPresent = true },
              ]
              Next = "WaitForWake"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "pending" },
              ]
              Next = "WaitBeforeProbe"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "terminal" },
                { Variable = "$.probe.succeeded", IsPresent = true },
                { Variable = "$.probe.succeeded", BooleanEquals = false },
                { Variable = "$.probe.credential_expired", IsPresent = true },
                { Variable = "$.probe.credential_expired", BooleanEquals = true },
                { Variable = "$.probe.attempt", IsPresent = true },
                { Variable = "$.probe.attempt", NumericLessThan = 1 },
              ]
              # A failed step can report expiry after making changes.
              Next = local.mutation_lane ? "CollectMutation" : "BookkeepCredentialRetry"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "complete" },
              ]
              Next = local.mutation_lane ? "CollectMutation" : "Collect"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "terminal" },
              ]
              Next = local.mutation_lane ? "CollectMutation" : "Collect"
            },
            {
              And = [
                { Variable = "$.probe.probe_status", IsPresent = true },
                { Variable = "$.probe.probe_status", StringEquals = "expired" },
              ]
              Next = "WriteFailureManifest"
            },
          ]
          Default = "WriteFailureManifest"
        }
        # The wake Lambda ends this wait when the done marker lands. Without a wake-up
        # it times out. Either way ProbeDone looks again, with the same input.
        WaitForWake = {
          Type     = "Task"
          Resource = "arn:aws:states:::aws-sdk:dynamodb:putItem.waitForTaskToken"
          Parameters = {
            TableName = "${var.project_name}-run-registry"
            Item = {
              pk         = { "S.$" = "States.Format('wake#{}', $.probe.exec_id)" }
              sk         = { S = "meta" }
              task_token = { "S.$" = "$$.Task.Token" }
              expire_ttl = { "N.$" = "$.probe.wake_expire_ttl" }
            }
          }
          TimeoutSecondsPath = "$.probe.poll_seconds"
          ResultPath         = null
          Catch = [
            { ErrorEquals = ["States.Timeout"], ResultPath = null, Next = "ProbeDone" },
            { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "WaitBeforeProbe" },
          ]
          Next = "ProbeDone"
        }
        WaitBeforeProbe = {
          Type    = "Wait"
          Seconds = 30
          Next    = "ProbeDone"
        }
        BookkeepCredentialRetry = {
          Type     = "Task"
          Resource = aws_lambda_function.this["persist-retry-attempt"].arn
          Parameters = {
            "event.$"                = "$"
            "execution_started_at.$" = "$$.Execution.StartTime"
          }
          ResultPath = "$"
          Retry      = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
          Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifestFailed" }]
          Next       = "PrepareAndSubmit"
        }
        WriteFailureManifest = {
          Type     = "Task"
          Resource = aws_lambda_function.this["write-failure-manifest"].arn
          Parameters = {
            "event.$"                = "$"
            "execution_started_at.$" = "$$.Execution.StartTime"
          }
          Retry      = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
          Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifestFailed" }]
          ResultPath = "$.failure"
          Next       = "FolderExecutionFailed"
        }
        FolderExecutionFailed = {
          Type      = "Fail"
          Error     = "FolderExecutionFailed"
          CausePath = "$.failure.failure_cause"
        }
        WriteFailureManifestFailed = {
          Type  = "Fail"
          Error = "WriteFailureManifestFailed"
          Cause = "failure manifest writer exhausted retries"
        }
      },
      merge([for lane in [var.lane] : {
        CollectMutation = {
          Type     = "Task"
          Resource = aws_lambda_function.this["collect"].arn
          Parameters = {
            "exec_id.$"             = "$.probe.exec_id"
            "attempt.$"             = "$.probe.attempt"
            "succeeded.$"           = "$.probe.succeeded"
            "credential_expired.$"  = "$.probe.credential_expired"
            "steps.$"               = "$.probe.steps"
            "error.$"               = "$.probe.error"
            "step_failure.$"        = "$.probe.step_failure"
            "pointers.$"            = "$.probe.pointers"
            "action.$"              = "$.action"
            "repo_name.$"           = "$.repo_name"
            "commit_hash.$"         = "$.commit_hash"
            "account_id.$"          = "$.account_id"
            "folder.$"              = "$.folder"
            "run_id.$"              = "$.run_id"
            "deadline_at.$"         = "$.deadline_at"
            "submitted_at.$"        = "$.probe.submitted_at"
            "source_plan_run_id.$"  = "$.source_plan_run_id"
            "rules_commit.$"        = "$.rules_commit"
            "rules_tree.$"          = "$.rules_tree"
            "step_index.$"          = "$.step_index"
            "pipeline_plan_focus.$" = "$.pipeline_plan_focus"
          }
          Retry = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
          Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifest" }]
          End   = true
        }
      } if lane != "read"]...),
      merge([for lane in [var.lane] : {
        Collect = {
          Type     = "Task"
          Resource = aws_lambda_function.this["collect"].arn
          Parameters = {
            "exec_id.$"             = "$.probe.exec_id"
            "attempt.$"             = "$.probe.attempt"
            "succeeded.$"           = "$.probe.succeeded"
            "credential_expired.$"  = "$.probe.credential_expired"
            "steps.$"               = "$.probe.steps"
            "error.$"               = "$.probe.error"
            "step_failure.$"        = "$.probe.step_failure"
            "pointers.$"            = "$.probe.pointers"
            "action.$"              = "$.action"
            "repo_name.$"           = "$.repo_name"
            "commit_hash.$"         = "$.commit_hash"
            "account_id.$"          = "$.account_id"
            "folder.$"              = "$.folder"
            "run_id.$"              = "$.run_id"
            "deadline_at.$"         = "$.deadline_at"
            "submitted_at.$"        = "$.probe.submitted_at"
            "rules_commit.$"        = "$.rules_commit"
            "rules_tree.$"          = "$.rules_tree"
            "step_index.$"          = "$.step_index"
            "pipeline_plan_focus.$" = "$.pipeline_plan_focus"
          }
          Retry = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
          Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "WriteFailureManifest" }]
          End   = true
        }
      } if lane == "read"]...)
    )
  })

  depends_on = [aws_iam_role_policy.sfn]
}
