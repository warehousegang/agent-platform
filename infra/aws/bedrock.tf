# Claude through Amazon Bedrock (ADR 0024). No key: the tasks sign with their own role. Without var.bedrock_models
# nobody has this permission.

locals {
  bedrock_profiles = [
    for m in var.bedrock_models : "arn:aws:bedrock:${var.region}:${var.aws_account_id}:inference-profile/${m}"
  ]
}

resource "aws_iam_role_policy" "bedrock" { # whichever task runs agents, so both
  for_each = length(var.bedrock_models) > 0 ? local.task_roles : toset([])
  name     = "bedrock"
  role     = aws_iam_role.task[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["bedrock:InvokeModel"], Resource = local.bedrock_profiles },
      {
        # A profile passes the request on to a region with room. The condition ties that to the profiles above.
        Effect    = "Allow"
        Action    = ["bedrock:InvokeModel"]
        Resource  = distinct([for m in var.bedrock_models : "arn:aws:bedrock:*::foundation-model/${replace(m, "/^(us|global)\\./", "")}"])
        Condition = { StringEquals = { "bedrock:InferenceProfileArn" = local.bedrock_profiles } }
      },
    ]
  })
}
