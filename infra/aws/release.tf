# Releases from GitHub (ADR 0032). None of it exists while var.release_from is empty.
# GitHub proves which repository and branch a job runs for, and AWS gives that job a login for an hour. No key is stored.

locals {
  releases = var.release_from == "" ? 0 : 1

  # The release script writes the version it released to the parameter, so the next apply keeps it.
  image_tag           = var.release_from == "" ? var.image_tag : aws_ssm_parameter.image_tag[0].insecure_value
  image_tag_parameter = "/${var.name}/image-tag"

  ecs_arn = "arn:aws:ecs:${var.region}:${var.aws_account_id}"
}

resource "aws_ssm_parameter" "image_tag" {
  count          = local.releases
  name           = local.image_tag_parameter
  type           = "String"
  insecure_value = var.image_tag # not a secret: it's a commit in a public repository

  lifecycle {
    ignore_changes = [insecure_value]
  }
}

resource "aws_iam_openid_connect_provider" "github" { # an account can have only one of these
  count          = local.releases
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "release" {
  count = local.releases
  name  = "${var.name}-release"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github[0].arn }
      Condition = { StringEquals = { # exactly this, so not a pull request, another branch or a fork
        "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        "token.actions.githubusercontent.com:sub" = "repo:${var.release_from}:ref:refs/heads/main"
      } }
    }]
  })
}

resource "aws_iam_role_policy" "release" {
  count = local.releases
  name  = "release"
  role  = aws_iam_role.release[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken", "ecs:DescribeTaskDefinition"] # AWS doesn't let these name a resource
        Resource = "*"
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:DescribeImages", "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:InitiateLayerUpload",
          "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage",
        ]
        Resource = aws_ecr_repository.app.arn
      },
      {
        Effect   = "Allow"
        Action   = "ecs:RegisterTaskDefinition"
        Resource = [for family in [var.name, "${var.name}-worker"] : "${local.ecs_arn}:task-definition/${family}:*"]
      },
      {
        Effect   = "Allow"
        Action   = ["ecs:DescribeServices", "ecs:UpdateService"]
        Resource = [for service in ["app", "worker"] : "${local.ecs_arn}:service/${var.name}/${service}"]
      },
      {
        Effect    = "Allow"
        Action    = "iam:PassRole" # a new version runs with the same roles as the last, and can be given no other
        Resource  = concat([aws_iam_role.start.arn], [for r in aws_iam_role.task : r.arn])
        Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } }
      },
      {
        Effect   = "Allow"
        Action   = "ssm:PutParameter"
        Resource = "arn:aws:ssm:${var.region}:${var.aws_account_id}:parameter${local.image_tag_parameter}"
      },
    ]
  })
}
