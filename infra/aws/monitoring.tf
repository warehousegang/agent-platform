resource "aws_sns_topic" "alerts" {
  name = "${var.name}-alerts"
}

resource "aws_sns_topic_subscription" "email" { # AWS emails a link that has to be clicked once
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

locals {
  load_balancer_dimensions = {
    LoadBalancer = aws_lb.main.arn_suffix
    TargetGroup  = aws_lb_target_group.app.arn_suffix
  }

  alarms = merge(
    local.running ? { # with nothing deployed yet, this one would always be on
      app-down = {
        description = "No healthy copy of the app for 5 minutes"
        namespace   = "AWS/ApplicationELB", metric = "HealthyHostCount", dimensions = local.load_balancer_dimensions
        statistic   = "Minimum", comparison = "LessThanThreshold", threshold = 1, minutes = 5, missing = "breaching"
      }
    } : {},
    var.workers > 0 ? {
      queue-slow = { # also what shows that no worker is running
        description = "A document has waited over 10 minutes for a worker"
        namespace   = "AWS/SQS", metric = "ApproximateAgeOfOldestMessage", dimensions = { QueueName = aws_sqs_queue.runs[0].name }
        statistic   = "Maximum", comparison = "GreaterThanThreshold", threshold = 600, minutes = 5, missing = "notBreaching"
      }
      queue-dead-letters = {
        description = "A note on the queue couldn't be dealt with"
        namespace   = "AWS/SQS", metric = "ApproximateNumberOfMessagesVisible", dimensions = { QueueName = aws_sqs_queue.dead[0].name }
        statistic   = "Maximum", comparison = "GreaterThanThreshold", threshold = 0, minutes = 5, missing = "notBreaching"
      }
    } : {},
    var.mail_domain == "" ? {} : {
      mail-dead-letters = {
        description = "An email couldn't be handed to the app. Its original is kept in S3 for 30 days"
        namespace   = "AWS/SQS", metric = "ApproximateNumberOfMessagesVisible", dimensions = { QueueName = aws_sqs_queue.mail_dead[0].name }
        statistic   = "Maximum", comparison = "GreaterThanThreshold", threshold = 0, minutes = 5, missing = "notBreaching"
      }
    },
    {
      app-errors = {
        description = "More than 5 server errors in 5 minutes"
        namespace   = "AWS/ApplicationELB", metric = "HTTPCode_Target_5XX_Count", dimensions = local.load_balancer_dimensions
        statistic   = "Sum", comparison = "GreaterThanThreshold", threshold = 5, minutes = 5, missing = "notBreaching"
      }
      database-storage = {
        description = "The database has under 2 GB of disk left"
        namespace   = "AWS/RDS", metric = "FreeStorageSpace", dimensions = { DBInstanceIdentifier = aws_db_instance.main.identifier }
        statistic   = "Minimum", comparison = "LessThanThreshold", threshold = 2 * 1024 * 1024 * 1024, minutes = 5, missing = "missing"
      }
      database-cpu = {
        description = "The database has been over 80% CPU for 15 minutes"
        namespace   = "AWS/RDS", metric = "CPUUtilization", dimensions = { DBInstanceIdentifier = aws_db_instance.main.identifier }
        statistic   = "Average", comparison = "GreaterThanThreshold", threshold = 80, minutes = 15, missing = "missing"
      }
    },
  )
}

resource "aws_cloudwatch_metric_alarm" "app" {
  for_each            = local.alarms
  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = each.value.description
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  dimensions          = each.value.dimensions
  statistic           = each.value.statistic
  comparison_operator = each.value.comparison
  threshold           = each.value.threshold
  period              = each.value.minutes * 60
  evaluation_periods  = 1
  treat_missing_data  = each.value.missing
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

resource "aws_budgets_budget" "monthly" { # the whole account, so leftovers count too
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  time_unit    = "MONTHLY"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"

  dynamic "notification" {
    for_each = { ACTUAL = 80, FORECASTED = 100 }
    content {
      notification_type          = notification.key
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}
