# Clients' documents by email (ADR 0028). None of it exists while var.mail_domain is empty.
# SES -> the mail in S3 and a note on SNS -> SQS -> a function that reads the mail -> the app, signed.

locals {
  mail       = var.mail_domain == "" ? 0 : 1
  mail_rules = "${var.name}-mail"
  # Written out, because the bucket must allow the rule before the rule can be made.
  mail_rule_arn = "arn:aws:ses:${var.region}:${var.aws_account_id}:receipt-rule-set/${local.mail_rules}:receipt-rule/clients"
}

resource "aws_ses_domain_identity" "mail" {
  count  = local.mail
  domain = var.mail_domain
}

resource "aws_ses_domain_dkim" "mail" { # shows AWS that the domain is yours. The DNS records are in outputs.tf
  count  = local.mail
  domain = aws_ses_domain_identity.mail[0].domain
}

# ------------------------------------------------------------ where the mail is kept

resource "aws_s3_bucket" "mail" {
  count         = local.mail
  bucket        = "${var.name}-mail-${var.aws_account_id}"
  force_destroy = true # copies, deleted after 30 days anyway. The documents are in the database
}

resource "aws_s3_bucket_public_access_block" "mail" {
  count                   = local.mail
  bucket                  = aws_s3_bucket.mail[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "mail" {
  count  = local.mail
  bucket = aws_s3_bucket.mail[0].id

  rule {
    id     = "delete-after-30-days"
    status = "Enabled"
    filter {}
    expiration {
      days = 30
    }
  }
}

resource "aws_s3_bucket_policy" "mail" {
  count  = local.mail
  bucket = aws_s3_bucket.mail[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "OnlyOurRuleStoresMail"
        Effect    = "Allow"
        Principal = { Service = "ses.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.mail[0].arn}/*"
        Condition = { StringEquals = { "aws:SourceAccount" = var.aws_account_id, "aws:SourceArn" = local.mail_rule_arn } }
      },
      {
        Sid       = "EncryptedConnectionsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.mail[0].arn, "${aws_s3_bucket.mail[0].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.mail]
}

# ------------------------------------------------------------ the notes about it

resource "aws_sns_topic" "mail" { # SES can't write to a queue itself
  count = local.mail
  name  = "${var.name}-mail"
}

resource "aws_sns_topic_policy" "mail" {
  count = local.mail
  arn   = aws_sns_topic.mail[0].arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ses.amazonaws.com" }
      Action    = "sns:Publish"
      Resource  = aws_sns_topic.mail[0].arn
      Condition = { StringEquals = { "aws:SourceAccount" = var.aws_account_id, "aws:SourceArn" = local.mail_rule_arn } }
    }]
  })
}

resource "aws_sqs_queue" "mail" {
  count                      = local.mail
  name                       = "${var.name}-mail"
  message_retention_seconds  = 4 * 24 * 3600
  visibility_timeout_seconds = 540 # six times the function's limit, as AWS advises
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.mail_dead[0].arn
    maxReceiveCount     = 20 # about three hours of trying
  })
}

resource "aws_sqs_queue" "mail_dead" {
  count                     = local.mail
  name                      = "${var.name}-mail-dead"
  message_retention_seconds = 14 * 24 * 3600
  sqs_managed_sse_enabled   = true
}

resource "aws_sqs_queue_policy" "mail" {
  count     = local.mail
  queue_url = aws_sqs_queue.mail[0].url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "sns.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = aws_sqs_queue.mail[0].arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_sns_topic.mail[0].arn } }
    }]
  })
}

resource "aws_sns_topic_subscription" "mail" {
  count                = local.mail
  topic_arn            = aws_sns_topic.mail[0].arn
  protocol             = "sqs"
  endpoint             = aws_sqs_queue.mail[0].arn
  raw_message_delivery = true
}

# ------------------------------------------------------------ receiving

resource "aws_ses_receipt_rule_set" "mail" {
  count         = local.mail
  rule_set_name = local.mail_rules
}

resource "aws_ses_receipt_rule" "mail" {
  count         = local.mail
  name          = "clients"
  rule_set_name = aws_ses_receipt_rule_set.mail[0].rule_set_name
  recipients    = [var.mail_domain] # any address there. The app decides which ones exist
  enabled       = true
  scan_enabled  = true # spam and viruses

  s3_action {
    position    = 1
    bucket_name = aws_s3_bucket.mail[0].id
    topic_arn   = aws_sns_topic.mail[0].arn
  }

  depends_on = [
    aws_s3_bucket_policy.mail, aws_sns_topic_policy.mail, aws_sqs_queue_policy.mail, aws_sns_topic_subscription.mail
  ]
}

resource "aws_ses_active_receipt_rule_set" "mail" { # an account has one active set in each region
  count         = local.mail
  rule_set_name = aws_ses_receipt_rule_set.mail[0].rule_set_name
  depends_on    = [aws_ses_receipt_rule.mail]
}

# ------------------------------------------------------------ the function

data "archive_file" "mail" {
  count       = local.mail
  type        = "zip"
  source_file = "${path.module}/mail/handler.py"
  output_path = "${path.module}/build/mail.zip"
}

resource "aws_cloudwatch_log_group" "mail" {
  count             = local.mail
  name              = "/aws/lambda/${var.name}-mail"
  retention_in_days = 30
}

resource "aws_iam_role" "mail" {
  count = local.mail
  name  = "${var.name}-mail"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "mail" { # it can read mail and hand it over. It has no way to the database
  count = local.mail
  name  = "mail"
  role  = aws_iam_role.mail[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:GetObject"], Resource = "${aws_s3_bucket.mail[0].arn}/*" },
      {
        Effect   = "Allow"
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
        Resource = aws_sqs_queue.mail[0].arn
      },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = aws_secretsmanager_secret.app["mail-key"].arn },
      { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = "${aws_cloudwatch_log_group.mail[0].arn}:*" },
    ]
  })
}

resource "aws_lambda_function" "mail" {
  count            = local.mail
  function_name    = "${var.name}-mail"
  role             = aws_iam_role.mail[0].arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "handler.handler"
  filename         = data.archive_file.mail[0].output_path
  source_code_hash = data.archive_file.mail[0].output_base64sha256
  timeout          = 90 # without workers the app runs the agent before it answers
  memory_size      = 512

  environment {
    variables = {
      APP_URL = local.public_url
      BUCKET  = aws_s3_bucket.mail[0].id
      KEY_ARN = aws_secretsmanager_secret.app["mail-key"].arn
    }
  }

  depends_on = [aws_iam_role_policy.mail, aws_cloudwatch_log_group.mail]
}

resource "aws_lambda_event_source_mapping" "mail" {
  count            = local.mail
  event_source_arn = aws_sqs_queue.mail[0].arn
  function_name    = aws_lambda_function.mail[0].arn
  batch_size       = 1 # one bad mail must not hold up another

  scaling_config {
    maximum_concurrency = 2 # a flood waits in the queue, not at the app
  }

  depends_on = [aws_iam_role_policy.mail]
}
