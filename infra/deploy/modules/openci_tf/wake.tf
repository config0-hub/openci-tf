# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
# A new <exec_id>/done object ends the wait of its folder run early. One Lambda
# serves all three run-folder lanes. Without it, the lanes look again on a timer.
resource "aws_iam_role" "wake" {
  name = "${var.project_name}-wake"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action = "sts:AssumeRole"
      Effect = "Allow"
      Principal = {
        Service = "lambda.amazonaws.com"
      }
    }]
  })

  tags = var.tags
}

resource "aws_iam_role_policy" "wake" {
  name = "${var.project_name}-wake-policy"
  role = aws_iam_role.wake.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem"]
        Resource = aws_dynamodb_table.run_registry.arn
      },
      # A task token names its own execution (resource-level scoping unsupported).
      {
        Effect   = "Allow"
        Action   = ["states:SendTaskSuccess"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.wake.arn}:*"
      },
    ]
  })
}

resource "aws_cloudwatch_log_group" "wake" {
  name              = "/aws/lambda/${var.project_name}-wake"
  retention_in_days = var.log_retention_days
  tags              = var.tags
}

resource "aws_lambda_function" "wake" {
  function_name = "${var.project_name}-wake"
  role          = aws_iam_role.wake.arn
  package_type  = "Image"
  image_uri     = var.ecr_image_uri
  timeout       = 30
  description   = "End a folder's wait when its done marker lands in S3"

  image_config {
    command = ["src.services.run_folder.wake.handler"]
  }

  environment {
    variables = {
      RUN_REGISTRY_TABLE_NAME = aws_dynamodb_table.run_registry.name
    }
  }

  tags = merge(var.tags, {
    Name = "${var.project_name}-wake"
  })

  depends_on = [aws_iam_role_policy.wake]
}

resource "aws_lambda_permission" "wake" {
  statement_id   = "AllowDoneBucketEvents"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.wake.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = var.done_bucket_arn
  source_account = local.account_id
}

# This resource owns every notification of the done bucket: S3 replaces the whole
# configuration on each write. S3 also checks the permission when it is written.
resource "aws_s3_bucket_notification" "wake" {
  bucket = var.done_bucket_name

  lambda_function {
    lambda_function_arn = aws_lambda_function.wake.arn
    events              = ["s3:ObjectCreated:*"]
    filter_suffix       = "/done"
  }

  depends_on = [aws_lambda_permission.wake]
}
