# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
locals {
  read_outer_lane_actions = ["plan", "plan_destroy", "drift", "report"]

  read_outer_machine_suffix = {
    plan         = "plan"
    plan_destroy = "plan-destroy"
    drift        = "drift"
    report       = "report"
  }

  intent_request_machine_suffix = {
    apply   = "apply-request"
    destroy = "destroy-request"
  }

  github_pr_delivery_machine_name      = "${var.project_name}-github-pr"
  github_pr_delivery_step_function_arn = "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${local.github_pr_delivery_machine_name}"

  read_outer_step_function_arns = {
    for action, suffix in local.read_outer_machine_suffix :
    action => "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-${suffix}"
  }

  intent_request_step_function_arns = {
    for action, suffix in local.intent_request_machine_suffix :
    action => "arn:aws:states:${local.region}:${local.account_id}:stateMachine:${var.project_name}-${suffix}"
  }

  outer_render_pr_parameters = {
    defer_github_publication = true
    "webhook_info.$"         = "$.webhook_info"
    "settings.$"             = "$.settings"
    "action.$"               = "$.action"
    "run_id.$"               = "$.run_id"
    "deadline_at.$"          = "$.deadline_at"
    "notification_target.$"  = "$.notification_target"
    "steps.$"                = "$.steps"
    "step_count.$"           = "$.step_count"
    "outcomes.$"             = "$.outcomes"
    "skipped.$"              = "$.skipped"
    "no_op_reason.$"         = "$.no_op_reason"
    "folders.$"              = "$.folders"
    "all_flag.$"             = "$.all_flag"
    "affected_flag.$"        = "$.affected_flag"
    "pipeline_plan_focus.$"  = "$.pipeline_plan_focus"
    "execution_arn.$"        = "$$.Execution.Id"
  }

  outer_github_delivery_start_input = {
    publish_pending_github_pr = true
    "run_id.$"                = "$.run_id"
    "webhook_info.$"          = "$.webhook_info"
    "settings.$"              = "$.settings"
    "action.$"                = "$.action"
    "notification_target.$"   = "$.notification_target"
    "execution_arn.$"         = "$$.Execution.Id"
  }

  outer_github_delivery_terminal_states = {
    StartGithubDelivery = {
      Type     = "Task"
      Resource = "arn:aws:states:::states:startExecution"
      Parameters = {
        StateMachineArn = local.github_pr_delivery_step_function_arn
        "Name.$"        = "States.Format('pub-{}', $.run_id)"
        Input           = local.outer_github_delivery_start_input
      }
      ResultPath = null
      Retry = [{
        ErrorEquals     = ["States.ServiceException", "States.TaskFailed", "States.Timeout", "States.ThrottlingException", "States.SdkClientException"]
        IntervalSeconds = 2
        MaxAttempts     = 5
        BackoffRate     = 2.0
      }]
      Catch = [
        { ErrorEquals = ["States.ExecutionAlreadyExists"], ResultPath = null, Next = "RouteAfterGithubDelivery" },
        { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "GithubDeliveryStartFailed" },
      ]
      Next = "RouteAfterGithubDelivery"
    }
    GithubDeliveryStartFailed = {
      Type  = "Fail"
      Error = "GithubDeliveryStartFailed"
      Cause = "deferred GitHub publication delivery could not be started"
    }
    RouteAfterGithubDelivery = {
      Type = "Choice"
      Choices = [
        {
          And = [
            { Variable = "$.render_flags.execution_failed", IsPresent = true },
            { Variable = "$.render_flags.execution_failed", BooleanEquals = true },
          ]
          Next = "FinalizeRun"
        },
      ]
      Default = "Done"
    }
    RenderPR = {
      Type       = "Task"
      Resource   = local.lambda_arns["render-pr"]
      Parameters = local.outer_render_pr_parameters
      ResultPath = "$.render_flags"
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FinalizeAfterRenderFailure" }]
      Next       = "RouteAfterRender"
    }
    RouteAfterRender = {
      Type = "Choice"
      Choices = [
        {
          And = [
            { Variable = "$.render_flags.pending_publication", IsPresent = true },
            { Variable = "$.render_flags.pending_publication", BooleanEquals = true },
          ]
          Next = "StartGithubDelivery"
        },
        {
          And = [
            { Variable = "$.config_resolution_failed", IsPresent = true },
            { Variable = "$.config_resolution_failed", BooleanEquals = true },
          ]
          Next = "FinalizeRun"
        },
        {
          And = [
            { Variable = "$.render_flags.execution_failed", IsPresent = true },
            { Variable = "$.render_flags.execution_failed", BooleanEquals = true },
          ]
          Next = "FinalizeRun"
        },
      ]
      Default = "Done"
    }
    FinalizeAfterRenderFailure = {
      Type       = "Task"
      Resource   = local.lambda_arns["finalize-run"]
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FinalizeRunFailed" }]
      Next       = "RenderPRFailed"
    }
    RenderPRFailed = {
      Type  = "Fail"
      Error = "RenderPRFailed"
      Cause = "final PR render failed"
    }
    RenderPipelineFailure = {
      Type     = "Task"
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        defer_github_publication = true
        "pipeline_failure.$"     = "$.pipeline_failure"
        "webhook_info.$"         = "$.webhook_info"
        "settings.$"             = "$.settings"
        "action.$"               = "$.action"
        "run_id.$"               = "$.run_id"
        "notification_target.$"  = "$.notification_target"
        "folders.$"              = "$.folders"
        "all_flag.$"             = "$.all_flag"
        "affected_flag.$"        = "$.affected_flag"
        "execution_arn.$"        = "$$.Execution.Id"
      }
      ResultPath = "$.render_flags"
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FinalizeRun" }]
      Next       = "RouteAfterRender"
    }
    FinalizeRun = {
      Type       = "Task"
      Resource   = local.lambda_arns["finalize-run"]
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FinalizeRunFailed" }]
      Next       = "PipelineFailed"
    }
    PipelineFailed = {
      Type  = "Fail"
      Error = "PipelineFailed"
      Cause = "openci-tf outer pipeline failed"
    }
    FinalizeRunFailed = {
      Type  = "Fail"
      Error = "FinalizeRunFailed"
      Cause = "registry finalization failed"
    }
    Done = { Type = "Pass", End = true }
  }

  read_outer_workflow_states = {
    ValidateAndResolve = {
      Type     = "Task"
      Resource = local.lambda_arns["validate-and-resolve"]
      Catch = [
        { ErrorEquals = ["ConfigResolutionError"], ResultPath = null, Next = "NormalizeConfigError" },
        { ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FailValidateAndResolve" },
      ]
      Next = "RenderPlaceholder"
    }
    RenderPlaceholder = {
      Type     = "Task"
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        placeholder             = true
        "webhook_info.$"        = "$.webhook_info"
        "settings.$"            = "$.settings"
        "action.$"              = "$.action"
        "run_id.$"              = "$.run_id"
        "notification_target.$" = "$.notification_target"
        "map_items.$"           = "$.map_items"
        "skipped.$"             = "$.skipped"
        "folders.$"             = "$.folders"
        "all_flag.$"            = "$.all_flag"
        "affected_flag.$"       = "$.affected_flag"
        "pipeline_plan_focus.$" = "$.pipeline_plan_focus"
        "execution_arn.$"       = "$$.Execution.Id"
        outcomes                = []
      }
      ResultPath = null
      Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NextStep" }]
      Next       = "NextStep"
    }
    NormalizeConfigError = {
      Type     = "Task"
      Resource = local.lambda_arns["render-pr"]
      Parameters = {
        normalize_config_error = true
        "state.$"              = "$"
      }
      Retry = [{ ErrorEquals = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
      Next  = "RenderPR"
    }
    NextStep = {
      Type    = "Choice"
      Choices = [{ Variable = "$.map_items[0]", IsPresent = true, Next = "RunFolders" }]
      Default = "RenderPR"
    }
    RunFolders = {
      Type           = "Map"
      ItemsPath      = "$.map_items"
      MaxConcurrency = var.run_folder_max_concurrency
      ResultPath     = "$.outcomes"
      ItemSelector = {
        "run_id.$"                     = "$$.Map.Item.Value.run_id"
        "folder.$"                     = "$$.Map.Item.Value.folder"
        "account_id.$"                 = "$$.Map.Item.Value.account_id"
        "account_binding.$"            = "$$.Map.Item.Value.b"
        "action.$"                     = "$$.Map.Item.Value.action"
        "attempt.$"                    = "$$.Map.Item.Value.attempt"
        "budget.$"                     = "$$.Map.Item.Value.budget"
        "deadline_at.$"                = "$$.Map.Item.Value.deadline_at"
        "step_index.$"                 = "$$.Map.Item.Value.step_index"
        "rules_commit.$"               = "$.map_shared.rules_commit"
        "rules_tree.$"                 = "$.map_shared.rules_tree"
        "pipeline_plan_focus.$"        = "$$.Map.Item.Value.pipeline_plan_focus"
        "folder_config.$"              = "$$.Map.Item.Value.c"
        "execution_id.$"               = "$$.Map.Item.Value.e"
        "upstream_urls.$"              = "$.map_shared.upstream_urls"
        "repo_name.$"                  = "$.map_shared.repo_name"
        "git_url.$"                    = "$.map_shared.git_url"
        "commit_hash.$"                = "$.map_shared.commit_hash"
        "ssm_openci_tf_github_token.$" = "$.map_shared.ssm_openci_tf_github_token"
        "ssm_infracost_api_key.$"      = "$.map_shared.ssm_infracost_api_key"
      }
      Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FailRunFolders" }]
      Iterator = {
        StartAt = "RunFolder"
        States = {
          RunFolder = {
            Type       = "Task"
            Resource   = "arn:aws:states:::states:startExecution.sync:2"
            Parameters = { "StateMachineArn" = var.run_folder_state_machine_arn, "Input.$" = "$" }
            ResultPath = "$.child_execution"
            Catch      = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "NormalizeFolderOutcome" }]
            Next       = "NormalizeFolderOutcome"
          }
          NormalizeFolderOutcome = {
            Type     = "Task"
            Resource = local.lambda_arns["render-pr"]
            Parameters = {
              normalize_folder_outcome = true
              "state.$"                = "$"
            }
            Retry = [{ ErrorEquals = ["Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException", "Lambda.TooManyRequestsException"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2.0 }]
            End   = true
          }
        }
      }
      Next = "RenderPR"
    }
    FailValidateAndResolve = {
      Type       = "Pass"
      Result     = { failed_step = "ValidateAndResolve" }
      ResultPath = "$.pipeline_failure"
      Next       = "RenderPipelineFailure"
    }
    FailRunFolders = {
      Type       = "Pass"
      Result     = { failed_step = "RunFolders" }
      ResultPath = "$.pipeline_failure"
      Next       = "RenderPipelineFailure"
    }
  }

  intent_request_workflow_states = {
    CreateIntent = {
      Type     = "Task"
      Resource = local.lambda_arns["intent-create"]
      Catch    = [{ ErrorEquals = ["States.ALL"], ResultPath = null, Next = "FailCreateIntent" }]
      Next     = "RouteAfterIntent"
    }
    RouteAfterIntent = {
      Type = "Choice"
      Choices = [{
        And = [
          { Variable = "$.intent_failed", IsPresent = true },
          { Variable = "$.intent_failed", BooleanEquals = true },
        ]
        Next = "IntentFailed"
      }]
      Default = "Done"
    }
    IntentFailed = {
      Type  = "Fail"
      Error = "IntentFailed"
      Cause = "apply/destroy intent gate failed"
    }
    FailCreateIntent = {
      Type = "Pass"
      Parameters = {
        failed_step = "CreateIntent"
        "action.$"  = "$.action"
      }
      ResultPath = "$.pipeline_failure"
      Next       = "RenderPipelineFailure"
    }
  }
}