locals {
  running    = var.image_tag != ""
  demo       = var.staff == null
  public_url = "https://${var.site_domain_live ? var.site_domain : aws_cloudfront_distribution.main.domain_name}"

  database_address = "${aws_db_instance.main.address}:5432/${aws_db_instance.main.db_name}?sslmode=verify-full&sslrootcert=/app/db/rds-global-bundle.pem"
}

resource "aws_ecr_repository" "app" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last ten images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/${var.name}/app"
  retention_in_days = 30
}

# ------------------------------------------------------------ permissions
# This role is ECS's own, for starting the container. The app itself gets no AWS permissions, except to add notes to the
# queue when there is one (queue.tf).

resource "aws_iam_role" "start" {
  name = "${var.name}-start"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ecs-tasks.amazonaws.com" }
      Condition = { StringEquals = { "aws:SourceAccount" = var.aws_account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "start" {
  name = "start"
  role = aws_iam_role.start.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken" # AWS doesn't let this one name a repository
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.app.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.app.arn}:*"
      },
      {
        Effect   = "Allow"
        Action   = "secretsmanager:GetSecretValue"
        Resource = [for s in aws_secretsmanager_secret.app : s.arn]
      },
    ]
  })
}

# ------------------------------------------------------------ the app

resource "aws_ecs_cluster" "main" {
  name = var.name
}

resource "aws_ecs_task_definition" "app" {
  family                   = var.name
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.app_cpu # on 256 a demo run takes about 8 seconds, on 512 about 4
  memory                   = var.app_cpu * 2
  track_latest             = var.release_from != "" # GitHub adds versions too, and the newest is the one to compare with
  execution_role_arn       = aws_iam_role.start.arn
  task_role_arn            = one([for k, r in aws_iam_role.task : r.arn if k == "app"]) # none without a queue or Bedrock

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name            = "app"
    image           = local.image
    essential       = true
    portMappings    = [{ containerPort = 8000, protocol = "tcp" }]
    linuxParameters = { initProcessEnabled = true } # cleans up after the single-use tool workers

    environment = concat([
      { name = "PORT", value = "8000" },
      # Offline model only, capped runs, write API closed. It ends only when there are staff who can sign in.
      { name = "DEMO_MODE", value = local.demo ? "1" : "0" },
      # No password here: Postgres clients read PGPASSWORD. The app derives the runtime login from this address.
      { name = "OWNER_DATABASE_URL", value = "postgresql://${aws_db_instance.main.username}@${local.database_address}" },
      { name = "PLATFORM_PUBLIC_URL", value = local.public_url },
      { name = "VISITOR_ADDRESS_HEADER", value = "CloudFront-Viewer-Address" },
      { name = "SECRETS_VERSION", value = tostring(var.secrets_version) }, # restarts the app when secrets change
      ], length(local.task_roles) > 0 ? [
      { name = "AWS_DEFAULT_REGION", value = var.region },
      ] : [], var.workers > 0 ? [
      { name = "RUN_QUEUE_URL", value = aws_sqs_queue.runs[0].url },
      ] : [], length(var.bedrock_models) > 0 ? [
      { name = "CLIENT_MODEL", value = var.bedrock_models[0] }, # what an engineer can move a client to
      ] : [], var.mail_domain == "" ? [] : [
      { name = "MAIL_DOMAIN", value = var.mail_domain },
      ], var.clients_repo == "" ? [] : [
      { name = "PLATFORM_CLIENT_FILES", value = var.clients_repo },
      ], local.demo ? [] : [
      { name = "PLATFORM_STAFF", value = jsonencode({
        sso    = { issuer = var.staff.issuer, client_id = var.staff.client_id }
        people = var.staff.people
      }) },
    ])

    secrets = concat([
      { name = "PGPASSWORD", valueFrom = aws_secretsmanager_secret.app["owner-db-password"].arn },
      { name = "APP_RUNTIME_PASSWORD", valueFrom = aws_secretsmanager_secret.app["app-runtime-password"].arn },
      { name = "PLATFORM_SIGNING_SECRET", valueFrom = aws_secretsmanager_secret.app["signing-secret"].arn },
      ], var.mail_domain == "" ? [] : [
      { name = "MAIL_KEY", valueFrom = aws_secretsmanager_secret.app["mail-key"].arn },
    ])

    logConfiguration = local.log_configuration
  }])
}

resource "aws_ecs_service" "app" {
  name            = "app"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.app.arn
  launch_type     = "FARGATE"
  desired_count   = local.running ? var.app_copies : 0 # Fargate spreads them over the two zones

  # The first start fills an empty database and runs the evals before it answers, which can take a few minutes.
  health_check_grace_period_seconds = 900

  deployment_circuit_breaker { # a version that can't start is rolled back
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = local.app_subnets
    security_groups  = [aws_security_group.app.id]
    assign_public_ip = !var.nat_gateway # the way out, when there's no NAT gateway
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = "app"
    container_port   = 8000
  }

  depends_on = [
    aws_lb_listener.http,
    aws_iam_role_policy.start,
    aws_iam_role_policy.task,
    aws_iam_role_policy.bedrock,
    aws_route.out,
    aws_route.app_out,
    aws_route_table_association.app,
    aws_vpc_endpoint.s3,
    aws_secretsmanager_secret_version.app,
    aws_vpc_security_group_egress_rule.app_to_https,
    aws_vpc_security_group_egress_rule.app_to_database,
    aws_vpc_security_group_ingress_rule.database_from_app,
  ]
}
