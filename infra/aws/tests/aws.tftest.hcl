# Runs the whole configuration against a stand-in for AWS: no account, no network, nothing created.
# That proves what the code asks for. It can't prove that AWS accepts it.

mock_provider "archive" {}

mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["zone-a", "zone-b", "zone-c"] }
  }
  mock_data "aws_ssoadmin_instances" {
    defaults = { arns = ["arn:aws:sso:::instance/ssoins-mock"], identity_store_ids = ["d-mock"] }
  }
  mock_data "aws_identitystore_group" {
    defaults = { group_id = "11111111-2222-3333-4444-555555555555" }
  }
  mock_resource "aws_ssoadmin_permission_set" {
    defaults = { arn = "arn:aws:sso:::permissionSet/ssoins-mock/ps-mock" }
  }
  mock_data "aws_ec2_managed_prefix_list" {
    defaults = { id = "pl-cloudfront" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_lb" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/mock/1" }
  }
  mock_resource "aws_lb_target_group" {
    defaults = { arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:targetgroup/mock/1" }
  }
  mock_resource "aws_ecs_task_definition" {
    defaults = { arn = "arn:aws:ecs:us-east-1:123456789012:task-definition/mock:1" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = {
      arn = "arn:aws:sqs:us-east-1:123456789012:mock"
      url = "https://sqs.us-east-1.amazonaws.com/123456789012/mock"
    }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:123456789012:mock" }
  }
  mock_resource "aws_cloudfront_distribution" {
    defaults = { domain_name = "d111111abcdef8.cloudfront.net" }
  }
  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:us-east-1:123456789012:certificate/mock"
      domain_validation_options = [{
        domain_name           = "app.example.com"
        resource_record_name  = "_proof.app.example.com."
        resource_record_type  = "CNAME"
        resource_record_value = "_proof.acm-validations.aws."
      }]
    }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:mock" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::mock" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:mock" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:123456789012:function:mock" }
  }
  mock_resource "aws_ses_domain_dkim" {
    defaults = { dkim_tokens = ["one", "two", "three"] }
  }
  mock_ephemeral "aws_secretsmanager_secret_version" {
    defaults = { secret_string = "not-a-real-password" }
  }
}

variables {
  aws_account_id = "123456789012"
  alert_email    = "alerts@example.com"
  image_tag      = "abc123"
}

run "network" {
  assert {
    condition = (
      aws_lb.main.internal
      && length(setintersection(aws_lb.main.subnets, aws_subnet.public[*].id)) == 0
      && aws_vpc_security_group_ingress_rule.load_balancer_from_cloudfront.prefix_list_id == "pl-cloudfront"
      && aws_vpc_security_group_ingress_rule.load_balancer_from_cloudfront.cidr_ipv4 == null
    )
    error_message = "Only CloudFront may reach the load balancer."
  }

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.app_from_load_balancer.referenced_security_group_id == aws_security_group.load_balancer.id
      && aws_vpc_security_group_ingress_rule.app_from_load_balancer.cidr_ipv4 == null
    )
    error_message = "Only the load balancer may reach the app."
  }

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.database_from_app.referenced_security_group_id == aws_security_group.app.id
      && aws_vpc_security_group_ingress_rule.database_from_app.cidr_ipv4 == null
      && aws_db_instance.main.publicly_accessible == false
    )
    error_message = "Only the app may reach the database."
  }

  assert {
    condition     = aws_cloudfront_distribution.main.default_cache_behavior[0].viewer_protocol_policy == "redirect-to-https"
    error_message = "Visitors must be moved to HTTPS."
  }
}

run "app" {
  assert {
    condition = contains(
      jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment, { name = "DEMO_MODE", value = "1" }
    )
    error_message = "The public site must run in demo mode."
  }

  assert {
    condition = (
      toset([for s in jsondecode(aws_ecs_task_definition.app.container_definitions)[0].secrets : s.name])
      == toset(["PGPASSWORD", "APP_RUNTIME_PASSWORD", "PLATFORM_SIGNING_SECRET"])
      && length([
        for e in jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment : e.name
        if can(regex("PASSWORD|SIGNING_SECRET", e.name)) || can(regex("://[^@/]*:[^@/]*@", e.value))
      ]) == 0
    )
    error_message = "Passwords must come from Secrets Manager, not from the task definition."
  }

  assert {
    condition     = strcontains(aws_ecs_task_definition.app.container_definitions, "sslmode=verify-full")
    error_message = "The app must check the database's certificate."
  }

  assert {
    condition = (
      aws_db_instance.main.password == null
      && alltrue([for v in aws_secretsmanager_secret_version.app : v.secret_string == null])
    )
    error_message = "Passwords must be write-only, or they end up in the Terraform state."
  }

  assert {
    condition     = aws_ecs_task_definition.app.task_role_arn == null
    error_message = "The app itself needs no AWS permissions."
  }
}

run "server_size_is_unchanged_unless_asked_for" {
  assert {
    condition     = tonumber(aws_ecs_task_definition.app.cpu) == 512 && tonumber(aws_ecs_task_definition.app.memory) == 1024
    error_message = "The app runs on half a CPU and 1 GB by default."
  }
}

run "bigger_server" {
  variables {
    app_cpu = 1024
  }
  assert {
    condition     = tonumber(aws_ecs_task_definition.app.cpu) == 1024 && tonumber(aws_ecs_task_definition.app.memory) == 2048
    error_message = "A whole CPU comes with 2 GB."
  }
}

run "server_size_must_be_one_fargate_has" {
  command = plan
  variables {
    app_cpu = 700
  }
  expect_failures = [var.app_cpu]
}

run "no_queue_unless_asked_for" {
  assert {
    condition = (
      length(aws_sqs_queue.runs) + length(aws_sqs_queue.dead) + length(aws_ecs_service.worker) + length(aws_iam_role.task) == 0
      && !strcontains(aws_ecs_task_definition.app.container_definitions, "RUN_QUEUE_URL")
    )
    error_message = "Without workers there must be no queue, or documents would wait forever."
  }
}

run "queue" {
  variables {
    workers = 2
  }

  assert {
    condition = (
      aws_ecs_service.worker[0].desired_count == 2
      && jsondecode(aws_ecs_task_definition.worker[0].container_definitions)[0].command == ["python", "-m", "agentplatform.queue_worker"]
      && alltrue([for t in [aws_ecs_task_definition.app, aws_ecs_task_definition.worker[0]] : contains(
        jsondecode(t.container_definitions)[0].environment, { name = "RUN_QUEUE_URL", value = aws_sqs_queue.runs[0].url }
      )])
    )
    error_message = "The app and the workers must use the same queue."
  }

  assert {
    condition = (
      toset([for s in jsondecode(aws_ecs_task_definition.worker[0].container_definitions)[0].secrets : s.name])
      == toset(["APP_RUNTIME_PASSWORD", "PLATFORM_SIGNING_SECRET"])
      && !strcontains(aws_ecs_task_definition.worker[0].container_definitions, "OWNER_DATABASE_URL")
      && strcontains(aws_ecs_task_definition.worker[0].container_definitions, "postgresql://app_runtime@")
      && strcontains(aws_ecs_task_definition.worker[0].container_definitions, "sslmode=verify-full")
    )
    error_message = "A worker must not get the database owner's login."
  }

  assert {
    condition = (
      jsondecode(aws_iam_role_policy.task["app"].policy).Statement == [
        { Action = ["sqs:SendMessage"], Effect = "Allow", Resource = aws_sqs_queue.runs[0].arn }
      ]
      && jsondecode(aws_iam_role_policy.task["worker"].policy).Statement == [{
        Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"], Effect = "Allow"
        Resource = aws_sqs_queue.runs[0].arn
      }]
    )
    error_message = "The app may only add notes, and a worker may only take them."
  }

  assert {
    condition = (
      jsondecode(aws_sqs_queue.runs[0].redrive_policy).deadLetterTargetArn == aws_sqs_queue.dead[0].arn
      && length(setintersection(keys(aws_cloudwatch_metric_alarm.app), ["queue-slow", "queue-dead-letters"])) == 2
    )
    error_message = "Notes nobody can deal with must be kept and raise an alarm."
  }

  assert {
    condition     = aws_vpc_security_group_ingress_rule.database_from_worker[0].referenced_security_group_id == aws_security_group.worker[0].id
    error_message = "The workers must be able to reach the database."
  }
}

run "bedrock" {
  variables {
    workers        = 1
    bedrock_models = ["us.anthropic.claude-haiku-5-5"]
  }

  assert {
    condition = (
      toset(keys(aws_iam_role_policy.bedrock)) == toset(["app", "worker"])
      && alltrue([for p in aws_iam_role_policy.bedrock : jsondecode(p.policy).Statement == [
        {
          Action   = ["bedrock:InvokeModel"], Effect = "Allow"
          Resource = ["arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-5-5"]
        },
        {
          Action   = ["bedrock:InvokeModel"], Effect = "Allow"
          Resource = ["arn:aws:bedrock:*::foundation-model/anthropic.claude-haiku-5-5"]
          Condition = { StringEquals = {
            "bedrock:InferenceProfileArn" = ["arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-haiku-5-5"]
          } }
        },
      ]])
    )
    error_message = "The app and the workers may use the named models, through their profiles, and nothing else."
  }

  assert {
    condition     = !can(regex("BEARER_TOKEN|API_KEY", aws_ecs_task_definition.app.container_definitions))
    error_message = "Bedrock is reached with the task's role, never with a key."
  }
}

run "bedrock_without_workers" {
  variables {
    bedrock_models = ["us.anthropic.claude-haiku-5-5"]
  }

  assert {
    condition = (
      keys(aws_iam_role_policy.bedrock) == ["app"]
      && length(aws_iam_role_policy.task) + length(aws_sqs_queue.runs) == 0
      && aws_ecs_task_definition.app.task_role_arn != null
      && contains(
        jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment, { name = "AWS_DEFAULT_REGION", value = "us-east-1" }
      )
    )
    error_message = "Without workers the app runs the agents, so it needs Bedrock itself."
  }

  assert {
    condition = contains(
      jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment,
      { name = "CLIENT_MODEL", value = "us.anthropic.claude-haiku-5-5" }
    )
    error_message = "The model that clients can be moved to must be one the app may use."
  }
}

run "bedrock_takes_no_wildcards" {
  command = plan

  variables {
    bedrock_models = ["us.anthropic.claude-*"]
  }

  expect_failures = [var.bedrock_models]
}

run "real" {
  variables {
    workers = 1
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  assert {
    condition = alltrue([for t in [aws_ecs_task_definition.app, aws_ecs_task_definition.worker[0]] : contains(
      jsondecode(t.container_definitions)[0].environment, { name = "DEMO_MODE", value = "0" }
    )])
    error_message = "With staff who can sign in, the app and the workers must both leave demo mode."
  }

  assert {
    condition = jsondecode(one([
      for e in jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment : e.value if e.name == "PLATFORM_STAFF"
      ])) == {
      sso    = { issuer = "https://example.okta.com", client_id = "0oa123" }
      people = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
    error_message = "The app must get exactly the staff that were named."
  }

  assert {
    condition = (
      aws_db_instance.main.deletion_protection
      && !aws_db_instance.main.skip_final_snapshot
      && aws_db_instance.main.final_snapshot_identifier != null
    )
    error_message = "A database with real documents must not be deleted by accident."
  }
}

run "no_staff_no_way_out_of_demo_mode" {
  command = plan

  variables {
    staff = { issuer = "https://example.okta.com", client_id = "0oa123", people = [] }
  }

  expect_failures = [var.staff]
}

run "nothing_runs_without_an_image" {
  variables {
    image_tag = ""
  }

  assert {
    condition     = aws_ecs_service.app.desired_count == 0 && !contains(keys(aws_cloudwatch_metric_alarm.app), "app-down")
    error_message = "The first apply must not start an app that has no image."
  }
}

run "cost" {
  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "75" && length(aws_budgets_budget.monthly.notification) == 2
    error_message = "There must be a budget with two warnings."
  }

  assert {
    condition = (
      aws_ecs_service.app.desired_count == 1
      && aws_db_instance.main.multi_az == false
      && aws_db_instance.main.instance_class == "db.t4g.micro"
    )
    error_message = "This slice is one small copy of each thing."
  }
}

run "encrypted_connections_only_and_no_change_on_every_apply" {
  command = plan
  assert {
    condition = [for p in aws_db_parameter_group.main.parameter : [p.name, p.value, p.apply_method]] == [
    ["rds.force_ssl", "1", "pending-reboot"]]
    error_message = "Say apply_method the way AWS reports it, or every apply shows a change that does nothing."
  }
}

run "no_mail_unless_asked_for" {
  assert {
    condition = (
      length(aws_ses_receipt_rule.mail) + length(aws_s3_bucket.mail) + length(aws_lambda_function.mail) + length(aws_sqs_queue.mail) == 0
      && !strcontains(aws_ecs_task_definition.app.container_definitions, "MAIL_")
      && !contains(keys(aws_secretsmanager_secret.app), "mail-key")
      && output.mail_dns_records == []
    )
    error_message = "Without a mail domain nothing may take in mail."
  }
}

run "mail" {
  variables {
    mail_domain = "mail.example.com"
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  assert {
    condition = (
      aws_ses_receipt_rule.mail[0].recipients == toset(["mail.example.com"])
      && aws_ses_receipt_rule.mail[0].scan_enabled
      && one(aws_ses_receipt_rule.mail[0].s3_action).topic_arn == aws_sns_topic.mail[0].arn
      && aws_ses_active_receipt_rule_set.mail[0].rule_set_name == aws_ses_receipt_rule_set.mail[0].rule_set_name
    )
    error_message = "Mail must be scanned, stored and announced, and only for the one domain."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.mail[0].block_public_policy && aws_s3_bucket_public_access_block.mail[0].restrict_public_buckets
      && one(one(aws_s3_bucket_lifecycle_configuration.mail[0].rule).expiration).days == 30
      && jsondecode(aws_s3_bucket_policy.mail[0].policy).Statement[0].Condition.StringEquals == {
        "aws:SourceAccount" = "123456789012"
        "aws:SourceArn"     = "arn:aws:ses:us-east-1:123456789012:receipt-rule-set/switchyard-mail:receipt-rule/clients"
      }
    )
    error_message = "Only our own rule may store mail, nobody outside may read it, and it goes after 30 days."
  }

  assert {
    condition = toset(flatten([for s in jsondecode(aws_iam_role_policy.mail[0].policy).Statement : s.Action])) == toset([
      "s3:GetObject", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes", "secretsmanager:GetSecretValue",
      "logs:CreateLogStream", "logs:PutLogEvents",
    ])
    error_message = "The mail function may read mail and hand it over, and nothing else."
  }

  assert {
    condition = (
      contains([for s in jsondecode(aws_ecs_task_definition.app.container_definitions)[0].secrets : s.name], "MAIL_KEY")
      && contains(jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment, { name = "MAIL_DOMAIN", value = "mail.example.com" })
      && toset(keys(aws_lambda_function.mail[0].environment[0].variables)) == toset(["APP_URL", "BUCKET", "KEY_ARN"])
    )
    error_message = "The key must come from Secrets Manager. The function gets its name, not its value."
  }

  assert {
    condition = (
      jsondecode(aws_sqs_queue.mail[0].redrive_policy).deadLetterTargetArn == aws_sqs_queue.mail_dead[0].arn
      && contains(keys(aws_cloudwatch_metric_alarm.app), "mail-dead-letters")
      && aws_lambda_event_source_mapping.mail[0].batch_size == 1
    )
    error_message = "Mail nobody can deal with must be kept and raise an alarm."
  }

  assert {
    condition = jsonencode(output.mail_dns_records) == jsonencode(concat(
      [{ type = "MX", name = "mail.example.com", value = "10 inbound-smtp.us-east-1.amazonaws.com" }],
      [for t in ["one", "two", "three"] : { type = "CNAME", name = "${t}._domainkey.mail.example.com", value = "${t}.dkim.amazonses.com" }],
    ))
    error_message = "Every DNS record must be under the mail domain, never on the domain itself."
  }
}

run "mail_not_on_the_domain_itself" {
  command = plan

  variables {
    mail_domain = "example.com"
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  expect_failures = [var.mail_domain]
}

run "mail_needs_staff" {
  command = plan

  variables {
    mail_domain = "mail.example.com"
  }

  expect_failures = [var.mail_domain]
}

run "own_address_waits_for_its_certificate" {
  variables {
    site_domain = "app.example.com"
  }

  assert {
    condition = (
      aws_acm_certificate.site[0].region == "us-east-1" && length(aws_cloudfront_distribution.main.aliases) == 0
      && output.url == "https://d111111abcdef8.cloudfront.net"
    )
    error_message = "Nothing may move until the certificate is issued."
  }

  assert {
    condition = jsonencode(output.site_dns_records) == jsonencode([
      { type = "CNAME", name = "_proof.app.example.com", value = "_proof.acm-validations.aws" },
      { type = "CNAME", name = "app.example.com", value = "d111111abcdef8.cloudfront.net" },
    ])
    error_message = "Both records must be under the site's own address."
  }
}

run "own_address" {
  variables {
    site_domain      = "app.example.com"
    site_domain_live = true
  }

  assert {
    condition = (
      aws_cloudfront_distribution.main.aliases == toset(["app.example.com"])
      && one(aws_cloudfront_distribution.main.viewer_certificate).acm_certificate_arn == aws_acm_certificate.site[0].arn
      && one(aws_cloudfront_distribution.main.viewer_certificate).minimum_protocol_version == "TLSv1.2_2021"
      && output.url == "https://app.example.com"
      && contains(jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment, { name = "PLATFORM_PUBLIC_URL", value = "https://app.example.com" })
    )
    error_message = "The site and the app must agree on the address, or no passkey works."
  }
}

run "own_address_needs_a_name" {
  command = plan

  variables {
    site_domain_live = true
  }

  expect_failures = [var.site_domain_live]
}

run "nothing_extra_unless_asked_for" {
  assert {
    condition = (
      length(aws_nat_gateway.main) + length(aws_eip.nat) + length(aws_vpc_endpoint.s3) + length(aws_wafv2_web_acl.site) == 0
      && aws_cloudfront_distribution.main.web_acl_id == null
      && one(aws_ecs_service.app.network_configuration).assign_public_ip
      && one(aws_ecs_service.app.network_configuration).subnets == toset(aws_subnet.public[*].id)
    )
    error_message = "The firewall and the gateway cost money, so they must be asked for."
  }
}

run "nat_gateway" {
  variables {
    nat_gateway = true
    workers     = 1
  }

  assert {
    condition = alltrue([for s in [aws_ecs_service.app, aws_ecs_service.worker[0]] :
      !one(s.network_configuration).assign_public_ip
      && one(s.network_configuration).subnets == toset(aws_subnet.app[*].id)
    ])
    error_message = "Neither the app nor a worker may have a public address."
  }

  assert {
    condition = (
      aws_nat_gateway.main[0].subnet_id == aws_subnet.public[0].id
      && aws_route.app_out[0].nat_gateway_id == aws_nat_gateway.main[0].id
      && aws_route.app_out[0].route_table_id == aws_route_table.app.id
      && toset(aws_route_table_association.app[*].subnet_id) == toset(aws_subnet.app[*].id)
      && alltrue([for a in aws_route_table_association.app : a.route_table_id == aws_route_table.app.id])
      && aws_vpc_endpoint.s3[0].route_table_ids == toset([aws_route_table.app.id])
    )
    error_message = "The app's only way out must be the gateway."
  }

  assert {
    condition = (
      length(setintersection(aws_db_subnet_group.main.subnet_ids, aws_subnet.app[*].id)) == 0
      && length(setintersection(aws_lb.main.subnets, aws_subnet.app[*].id)) == 0
      && alltrue([for a in aws_route_table_association.private : a.route_table_id == aws_route_table.private.id])
      && aws_route_table.private.id != aws_route_table.app.id
    )
    error_message = "The database and the load balancer must stay where there's no way out at all."
  }
}

run "second_copies" {
  variables {
    app_copies       = 2
    standby_database = true
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  assert {
    condition = (
      aws_ecs_service.app.desired_count == 2 && aws_db_instance.main.multi_az
      && length(distinct(aws_subnet.public[*].availability_zone)) == 2
      && length(distinct(aws_subnet.app[*].availability_zone)) == 2
    )
    error_message = "There must be two copies of the app and of the database, in two zones."
  }
}

run "one_copy_of_the_demo" {
  command = plan
  variables {
    app_copies = 2
  }
  expect_failures = [var.app_copies]
}

run "firewall" {
  variables {
    firewall = true
  }

  assert {
    condition = (
      aws_wafv2_web_acl.site[0].scope == "CLOUDFRONT" && aws_wafv2_web_acl.site[0].region == "us-east-1"
      && aws_cloudfront_distribution.main.web_acl_id == aws_wafv2_web_acl.site[0].arn
    )
    error_message = "The firewall must be on the site."
  }

  assert {
    condition = { for r in aws_wafv2_web_acl.site[0].rule : r.name => r.priority } == {
      too-many-requests                     = 0
      AWSManagedRulesAmazonIpReputationList = 1
      AWSManagedRulesCommonRuleSet          = 2
      AWSManagedRulesKnownBadInputsRuleSet  = 3
    }
    error_message = "The limit on requests comes first, then AWS's rules."
  }

  assert {
    condition = alltrue([for r in aws_wafv2_web_acl.site[0].rule :
      length(one(r.action).block) == 1
      && one(one(r.statement).rate_based_statement).aggregate_key_type == "IP"
      && length(one(one(r.statement).rate_based_statement).scope_down_statement) == 0
    if r.name == "too-many-requests"])
    error_message = "Too many requests from one address must be blocked, on every page."
  }

  assert {
    condition = alltrue([for r in aws_wafv2_web_acl.site[0].rule :
      length(one(r.override_action).none) == 1 && length(one(r.override_action).count) == 0
      && toset(one(one(r.statement).managed_rule_group_statement).rule_action_override[*].name) == toset(
        r.name != "AWSManagedRulesCommonRuleSet" ? [] : [
          "SizeRestrictions_BODY", "CrossSiteScripting_BODY", "GenericLFI_BODY", "GenericRFI_BODY", "EC2MetaDataSSRF_BODY",
          "NoUserAgent_HEADER",
      ])
    if r.name != "too-many-requests"])
    error_message = "AWS's rules must block, except those that would refuse a client's document."
  }

  assert {
    condition = alltrue([for r in aws_wafv2_web_acl.site[0].rule : [
      for m in one(one(one(one(r.statement).managed_rule_group_statement).scope_down_statement).not_statement).statement[*].byte_match_statement[0] :
      [m.search_string, m.positional_constraint]
    ] == [["/v1/mail", "EXACTLY"]] if r.name != "too-many-requests"])
    error_message = "Only the signed email address of the site may skip AWS's rules."
  }
}

run "releases_by_hand_and_no_trail_unless_asked_for" {
  assert {
    condition = (
      length(aws_iam_role.release) + length(aws_iam_openid_connect_provider.github) + length(aws_ssm_parameter.image_tag) == 0
      && length(aws_cloudtrail.account) + length(aws_s3_bucket.audit) == 0
      && output.release_role == null
    )
    error_message = "GitHub gets no way in unless it's asked for."
  }
}

run "releases" {
  variables {
    release_from = "octo-org@123/octo-repo@456"
    workers      = 1
  }

  assert {
    condition = jsondecode(aws_iam_role.release[0].assume_role_policy).Statement == [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = aws_iam_openid_connect_provider.github[0].arn }
      Condition = { StringEquals = {
        "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
        "token.actions.githubusercontent.com:sub" = "repo:octo-org@123/octo-repo@456:ref:refs/heads/main"
      } }
    }]
    error_message = "Only the main branch of the named repository may release."
  }

  assert {
    condition = {
      for s in jsondecode(aws_iam_role_policy.release[0].policy).Statement : join(" ", flatten([s.Action])) => flatten([s.Resource])
      } == {
      "ecr:GetAuthorizationToken ecs:DescribeTaskDefinition" = ["*"]
      "ecr:DescribeImages ecr:BatchCheckLayerAvailability ecr:BatchGetImage ecr:InitiateLayerUpload ecr:UploadLayerPart ecr:CompleteLayerUpload ecr:PutImage" = [
        aws_ecr_repository.app.arn
      ]
      "ecs:RegisterTaskDefinition" = [
        "arn:aws:ecs:us-east-1:123456789012:task-definition/switchyard:*",
        "arn:aws:ecs:us-east-1:123456789012:task-definition/switchyard-worker:*",
      ]
      "ecs:DescribeServices ecs:UpdateService" = [
        "arn:aws:ecs:us-east-1:123456789012:service/switchyard/app",
        "arn:aws:ecs:us-east-1:123456789012:service/switchyard/worker",
      ]
      "iam:PassRole"     = concat([aws_iam_role.start.arn], [for r in aws_iam_role.task : r.arn])
      "ssm:PutParameter" = ["arn:aws:ssm:us-east-1:123456789012:parameter/switchyard/image-tag"]
    }
    error_message = "The release role may release a version, and nothing else."
  }

  assert {
    condition = alltrue([for t in [aws_ecs_task_definition.app, aws_ecs_task_definition.worker[0]] :
      endswith(jsondecode(t.container_definitions)[0].image, ":abc123")
    ])
    error_message = "Turning releases on must not change the version."
  }
}

run "an_apply_keeps_the_released_version" {
  variables {
    release_from = "octo-org@123/octo-repo@456"
    image_tag    = "another" # as if the settings file were out of date
  }

  assert {
    condition     = endswith(jsondecode(aws_ecs_task_definition.app.container_definitions)[0].image, ":abc123")
    error_message = "The version comes from the last release, not from the settings file."
  }
}

run "releases_need_githubs_numbers" {
  command = plan
  variables {
    release_from = "octo-org/octo-repo"
  }
  expect_failures = [var.release_from]
}

run "audit_trail" {
  variables {
    audit_trail = true
  }

  assert {
    condition = (
      aws_cloudtrail.account[0].is_multi_region_trail && aws_cloudtrail.account[0].include_global_service_events
      && aws_cloudtrail.account[0].enable_log_file_validation && aws_cloudtrail.account[0].enable_logging
      && aws_cloudtrail.account[0].s3_bucket_name == aws_s3_bucket.audit[0].id
    )
    error_message = "Every region and every sign-in must be recorded, in records that show if they were changed."
  }

  assert {
    condition = (
      aws_s3_bucket_public_access_block.audit[0].block_public_policy && aws_s3_bucket_public_access_block.audit[0].restrict_public_buckets
      && !aws_s3_bucket.audit[0].force_destroy
      && one(one(aws_s3_bucket_lifecycle_configuration.audit[0].rule).expiration).days == 365
      && [for s in jsondecode(aws_s3_bucket_policy.audit[0].policy).Statement : s.Condition.StringEquals["aws:SourceArn"] if s.Effect == "Allow"] == [
        "arn:aws:cloudtrail:us-east-1:123456789012:trail/switchyard", "arn:aws:cloudtrail:us-east-1:123456789012:trail/switchyard",
      ]
    )
    error_message = "Only our own trail may write the records, nobody outside may read them, and they're kept for a year."
  }
}

run "clients_from_github" {
  variables {
    clients_repo = "someone@123/clients@456"
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  assert {
    condition = contains(jsondecode(aws_ecs_task_definition.app.container_definitions)[0].environment,
    { name = "PLATFORM_CLIENT_FILES", value = "someone@123/clients@456" })
    error_message = "The app must know which repository its clients come from."
  }
}

run "clients_from_github_need_the_numbers" {
  command = plan

  variables {
    clients_repo = "someone/clients"
    staff = {
      issuer    = "https://example.okta.com"
      client_id = "0oa123"
      people    = [{ id = "alex", email = "alex@example.com", roles = ["fde"] }]
    }
  }

  expect_failures = [var.clients_repo]
}

run "clients_from_github_need_staff" {
  command = plan

  variables {
    clients_repo = "someone@123/clients@456"
  }

  expect_failures = [var.clients_repo]
}

run "nobody_signs_in_to_aws_unless_asked" {
  assert {
    condition     = length(aws_ssoadmin_permission_set.people) == 0 && length(aws_ssoadmin_account_assignment.people) == 0
    error_message = "AWS logins must be off by default."
  }
}

run "aws_logins" {
  variables {
    aws_logins = { engineers = "aws-engineers", admins = "aws-admins" }
  }

  assert {
    condition     = alltrue([for p in aws_ssoadmin_permission_set.people : p.session_duration == "PT1H"]) && length(aws_ssoadmin_permission_set.people) == 2
    error_message = "Both logins must end after an hour."
  }

  assert {
    condition = (
      length(aws_ssoadmin_account_assignment.people) == 2
      && alltrue([for a in aws_ssoadmin_account_assignment.people : a.principal_type == "GROUP" && a.target_id == "123456789012"])
      && data.aws_identitystore_group.people["engineer"].alternate_identifier[0].unique_attribute[0].attribute_value == "aws-engineers"
      && data.aws_identitystore_group.people["admin"].alternate_identifier[0].unique_attribute[0].attribute_value == "aws-admins"
    )
    error_message = "Each group must get its own access, to this account only."
  }

  assert {
    condition = alltrue([
      for a in flatten([for s in jsondecode(aws_ssoadmin_permission_set_inline_policy.engineer[0].inline_policy).Statement : s.Action if s.Effect == "Allow"]) :
      can(regex("^[a-z]+:(Describe|Get|List|Filter|StartQuery$|StopQuery$|StartLiveTail$)", a))
    ])
    error_message = "An engineer may look, and change nothing."
  }

  assert {
    condition = length(setsubtract(
      ["secretsmanager:GetSecretValue", "secretsmanager:BatchGetSecretValue", "s3:GetObject*", "sqs:ReceiveMessage", "ecs:ExecuteCommand",
      "ecs:DescribeTaskDefinition", "rds-db:connect", "rds-data:*", "sts:AssumeRole"],
      flatten([for s in jsondecode(aws_ssoadmin_permission_set_inline_policy.engineer[0].inline_policy).Statement : s.Action if s.Effect == "Deny" && s.Resource == "*"])
    )) == 0
    error_message = "An engineer must be refused secrets, client mail, queued messages and the database, whatever is allowed later."
  }
}

run "aws_logins_need_two_groups" {
  command = plan

  variables {
    aws_logins = { engineers = "aws-people", admins = "aws-people" }
  }

  expect_failures = [var.aws_logins]
}
