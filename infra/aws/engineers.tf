# AWS logins for people (ADR 0037). They sign in through the staff provider and get a login that ends after an hour.
# The people and their groups come from that provider. Only what each group may do is decided here.

data "aws_ssoadmin_instances" "main" {
  count = local.logins
}

data "aws_identitystore_group" "people" {
  for_each          = local.login_groups
  identity_store_id = local.identity_store

  alternate_identifier {
    unique_attribute {
      attribute_path  = "DisplayName"
      attribute_value = each.value
    }
  }
}

locals {
  logins         = var.aws_logins == null ? 0 : 1
  login_groups   = var.aws_logins == null ? {} : { engineer = var.aws_logins.engineers, admin = var.aws_logins.admins }
  identity_store = one(flatten(data.aws_ssoadmin_instances.main[*].identity_store_ids))
  identity_admin = one(flatten(data.aws_ssoadmin_instances.main[*].arns))
}

resource "aws_ssoadmin_permission_set" "people" {
  for_each         = local.login_groups
  name             = "${var.name}-${each.key}"
  description      = each.key == "admin" ? "Everything, for changing the setup" : "See whether the system is healthy, change nothing"
  instance_arn     = local.identity_admin
  session_duration = "PT1H"
}

resource "aws_ssoadmin_managed_policy_attachment" "admin" {
  count              = local.logins
  instance_arn       = local.identity_admin
  managed_policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
  permission_set_arn = aws_ssoadmin_permission_set.people["admin"].arn
}

resource "aws_ssoadmin_permission_set_inline_policy" "engineer" {
  count              = local.logins
  instance_arn       = local.identity_admin
  permission_set_arn = aws_ssoadmin_permission_set.people["engineer"].arn
  inline_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ReadTheLogs"
        Effect = "Allow"
        Action = ["logs:DescribeLogStreams", "logs:FilterLogEvents", "logs:GetLogEvents", "logs:StartLiveTail", "logs:StartQuery"]
        Resource = concat(["${aws_cloudwatch_log_group.app.arn}", "${aws_cloudwatch_log_group.app.arn}:*"],
        flatten([for g in aws_cloudwatch_log_group.mail : [g.arn, "${g.arn}:*"]]))
      },
      {
        Sid    = "SeeHowItIsDoing" # names, states and numbers
        Effect = "Allow"
        Action = [
          "cloudwatch:DescribeAlarmHistory", "cloudwatch:DescribeAlarms", "cloudwatch:GetMetricData",
          "cloudwatch:GetMetricStatistics", "cloudwatch:ListMetrics",
          "ecs:DescribeClusters", "ecs:DescribeServices", "ecs:DescribeTasks", "ecs:ListClusters", "ecs:ListServices", "ecs:ListTasks",
          "elasticloadbalancing:DescribeTargetGroups", "elasticloadbalancing:DescribeTargetHealth",
          "logs:DescribeLogGroups", "logs:GetQueryResults", "logs:StopQuery",
          "rds:DescribeDBInstances", "rds:DescribeEvents",
          "sqs:GetQueueAttributes", "sqs:GetQueueUrl", "sqs:ListQueues",
        ]
        Resource = "*"
      },
      {
        Sid    = "NeverClientsDataOrSecrets" # a refusal wins over anything allowed later
        Effect = "Deny"
        Action = [
          "bedrock:InvokeModel*", "ecs:DescribeTaskDefinition", "ecs:ExecuteCommand", "rds-data:*", "rds-db:connect",
          "s3:GetObject*", "secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue",
          "sqs:ReceiveMessage", "sts:AssumeRole",
        ]
        Resource = "*"
      },
    ]
  })
}

resource "aws_ssoadmin_account_assignment" "people" {
  for_each           = local.login_groups
  instance_arn       = local.identity_admin
  permission_set_arn = aws_ssoadmin_permission_set.people[each.key].arn
  principal_type     = "GROUP"
  principal_id       = data.aws_identitystore_group.people[each.key].group_id
  target_type        = "AWS_ACCOUNT"
  target_id          = var.aws_account_id

  depends_on = [aws_ssoadmin_managed_policy_attachment.admin, aws_ssoadmin_permission_set_inline_policy.engineer]
}
