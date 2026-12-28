# The web firewall (ADR 0031). It stops known attacks and floods at CloudFront, before they reach us. It isn't what keeps
# clients apart or decides what an agent may do: the app and the database do that, with or without it.

locals {
  # AWS writes and updates these rules. The ones listed under "count" are noted but don't block.
  firewall_groups = {
    AWSManagedRulesAmazonIpReputationList = { priority = 1, count = [] }
    AWSManagedRulesCommonRuleSet = { priority = 2, count = [
      "SizeRestrictions_BODY", # it blocks anything over 8 KB, and documents are larger
      # These look for attacks in the text people send. Ours is documents, which may hold any text at all.
      "CrossSiteScripting_BODY", "GenericLFI_BODY", "GenericRFI_BODY", "EC2MetaDataSSRF_BODY",
      "NoUserAgent_HEADER", # clients' own systems call the API, and not all of them send one
    ] }
    AWSManagedRulesKnownBadInputsRuleSet = { priority = 3, count = [] }
  }
}

resource "aws_wafv2_web_acl" "site" {
  count  = var.firewall ? 1 : 0
  region = "us-east-1" # the only region CloudFront takes a firewall from
  name   = var.name
  scope  = "CLOUDFRONT"

  default_action {
    allow {}
  }

  rule {
    name     = "too-many-requests"
    priority = 0

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit                 = 2000 # in 5 minutes. An office shares one address
        evaluation_window_sec = 300
        aggregate_key_type    = "IP"
      }
    }

    visibility_config {
      metric_name                = "too-many-requests"
      cloudwatch_metrics_enabled = true
      sampled_requests_enabled   = true
    }
  }

  dynamic "rule" {
    for_each = local.firewall_groups
    content {
      name     = rule.key
      priority = rule.value.priority

      override_action {
        none {} # the group's rules act as AWS set them, apart from those above
      }

      statement {
        managed_rule_group_statement {
          vendor_name = "AWS"
          name        = rule.key

          dynamic "rule_action_override" {
            for_each = rule.value.count
            content {
              name = rule_action_override.value
              action_to_use {
                count {}
              }
            }
          }

          # Not for clients' email, which our own function delivers from an address AWS shares among customers. The app
          # takes nothing there that isn't signed with a key only the two of them have.
          scope_down_statement {
            not_statement {
              statement {
                byte_match_statement {
                  search_string         = "/v1/mail"
                  positional_constraint = "EXACTLY"
                  field_to_match {
                    uri_path {}
                  }
                  text_transformation {
                    priority = 0
                    type     = "NONE"
                  }
                }
              }
            }
          }
        }
      }

      visibility_config {
        metric_name                = rule.key
        cloudwatch_metrics_enabled = true
        sampled_requests_enabled   = true
      }
    }
  }

  visibility_config {
    metric_name                = var.name
    cloudwatch_metrics_enabled = true
    sampled_requests_enabled   = true
  }

  lifecycle {
    create_before_destroy = true # AWS won't delete a firewall that a site still uses, so the site lets go first
  }
}
