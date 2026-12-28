# The run queue and its workers (ADR 0023). None of it exists while var.workers is 0, and the app then runs agents
# inside the request.

locals {
  queue = var.workers > 0 ? 1 : 0

  # Written so that both containers get the same image and the same way of logging.
  image = "${aws_ecr_repository.app.repository_url}:${local.running ? local.image_tag : "none"}"
  log_configuration = {
    logDriver = "awslogs"
    options = {
      awslogs-group         = aws_cloudwatch_log_group.app.name
      awslogs-region        = var.region
      awslogs-stream-prefix = "app"
    }
  }

  # One role for each task that needs something in AWS.
  task_roles = toset(concat(
    var.workers > 0 || length(var.bedrock_models) > 0 ? ["app"] : [],
    var.workers > 0 ? ["worker"] : [],
  ))

  # On the queue the app can only add notes, and a worker can only take them.
  queue_permissions = var.workers > 0 ? {
    app    = ["sqs:SendMessage"]
    worker = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"]
  } : {}
}

resource "aws_sqs_queue" "runs" { # a standard queue. Notes carry the client as their group, which makes it a fair one
  count                      = local.queue
  name                       = "${var.name}-runs"
  message_retention_seconds  = 4 * 24 * 3600
  visibility_timeout_seconds = 330 # the worker asks for the same, see queue_worker.py
  receive_wait_time_seconds  = 20
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dead[0].arn
    maxReceiveCount     = 20 # a failed run is given up after 3 by the worker. This is for notes nothing can be done with
  })
}

resource "aws_sqs_queue" "dead" {
  count                     = local.queue
  name                      = "${var.name}-runs-dead"
  message_retention_seconds = 14 * 24 * 3600
  sqs_managed_sse_enabled   = true
}

resource "aws_iam_role" "task" {
  for_each           = local.task_roles
  name               = "${var.name}-${each.key}"
  assume_role_policy = aws_iam_role.start.assume_role_policy # ECS tasks in this account
}

resource "aws_iam_role_policy" "task" {
  for_each = local.queue_permissions
  name     = "queue"
  role     = aws_iam_role.task[each.key].id
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = each.value, Resource = aws_sqs_queue.runs[0].arn }]
  })
}

# ------------------------------------------------------------ the worker

resource "aws_security_group" "worker" {
  count       = local.queue
  name        = "${var.name}-worker"
  description = "Nothing in, the database and HTTPS out"
  vpc_id      = aws_vpc.main.id
}

resource "aws_vpc_security_group_egress_rule" "worker_to_database" {
  count                        = local.queue
  security_group_id            = aws_security_group.worker[0].id
  referenced_security_group_id = aws_security_group.database.id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_vpc_security_group_egress_rule" "worker_to_https" { # the queue, the image, the secrets and the logs
  count             = local.queue
  security_group_id = aws_security_group.worker[0].id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
}

resource "aws_vpc_security_group_ingress_rule" "database_from_worker" {
  count                        = local.queue
  security_group_id            = aws_security_group.database.id
  referenced_security_group_id = aws_security_group.worker[0].id
  ip_protocol                  = "tcp"
  from_port                    = 5432
  to_port                      = 5432
}

resource "aws_ecs_task_definition" "worker" {
  count                    = local.queue
  family                   = "${var.name}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  track_latest             = var.release_from != ""
  execution_role_arn       = aws_iam_role.start.arn
  task_role_arn            = aws_iam_role.task["worker"].arn

  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }

  container_definitions = jsonencode([{
    name            = "worker"
    image           = local.image
    command         = ["python", "-m", "agentplatform.queue_worker"]
    essential       = true
    stopTimeout     = 120 # time to finish the run in hand. If that isn't enough, its note comes back
    linuxParameters = { initProcessEnabled = true }

    environment = [
      { name = "DEMO_MODE", value = local.demo ? "1" : "0" },
      { name = "AWS_DEFAULT_REGION", value = var.region },
      { name = "RUN_QUEUE_URL", value = aws_sqs_queue.runs[0].url },
      { name = "DATABASE_URL", value = "postgresql://app_runtime@${local.database_address}" }, # never the owner's login
      { name = "SECRETS_VERSION", value = tostring(var.secrets_version) },
    ]

    secrets = [
      { name = "APP_RUNTIME_PASSWORD", valueFrom = aws_secretsmanager_secret.app["app-runtime-password"].arn },
      { name = "PLATFORM_SIGNING_SECRET", valueFrom = aws_secretsmanager_secret.app["signing-secret"].arn },
    ]

    logConfiguration = local.log_configuration
  }])
}

resource "aws_ecs_service" "worker" {
  count           = local.queue
  name            = "worker"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.worker[0].arn
  launch_type     = "FARGATE"
  desired_count   = local.running ? var.workers : 0

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = local.app_subnets
    security_groups  = [aws_security_group.worker[0].id]
    assign_public_ip = !var.nat_gateway # the way out, as for the app. Nothing can connect to it
  }

  depends_on = [
    aws_ecs_service.app, # it brings the database up to date when it starts
    aws_iam_role_policy.start,
    aws_iam_role_policy.task,
    aws_iam_role_policy.bedrock,
    aws_vpc_security_group_egress_rule.worker_to_https,
    aws_vpc_security_group_egress_rule.worker_to_database,
    aws_vpc_security_group_ingress_rule.database_from_worker,
  ]
}
