# CloudFront gives the site an HTTPS address without buying a domain, and reaches the load balancer over
# AWS's network, so the load balancer has no public address at all.

resource "aws_lb" "main" {
  name                       = var.name
  internal                   = true
  load_balancer_type         = "application"
  subnets                    = aws_subnet.private[*].id
  security_groups            = [aws_security_group.load_balancer.id]
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "app" {
  name                 = var.name
  vpc_id               = aws_vpc.main.id
  target_type          = "ip"
  protocol             = "HTTP"
  port                 = 8000
  deregistration_delay = 30

  health_check {
    path = "/healthz"
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.main.arn
  protocol          = "HTTP"
  port              = 80

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.app.arn
  }
}

resource "aws_cloudfront_vpc_origin" "main" {
  vpc_origin_endpoint_config {
    name                   = var.name
    arn                    = aws_lb.main.arn
    http_port              = 80
    https_port             = 443
    origin_protocol_policy = "http-only"

    origin_ssl_protocols { # required, though unused with http-only
      items    = ["TLSv1.2"]
      quantity = 1
    }
  }

  depends_on = [aws_internet_gateway.main]
}

data "aws_cloudfront_cache_policy" "none" {
  name = "Managed-CachingDisabled"
}

data "aws_cloudfront_origin_request_policy" "everything" { # includes CloudFront-Viewer-Address
  name = "Managed-AllViewerAndCloudFrontHeaders-2022-06"
}

resource "aws_cloudfront_distribution" "main" {
  enabled         = true
  comment         = var.name
  http_version    = "http2and3"
  is_ipv6_enabled = true
  price_class     = "PriceClass_100"
  aliases         = var.site_domain_live ? [var.site_domain] : []
  web_acl_id      = one(aws_wafv2_web_acl.site[*].arn)

  origin {
    origin_id   = "app"
    domain_name = aws_lb.main.dns_name

    vpc_origin_config {
      vpc_origin_id       = aws_cloudfront_vpc_origin.main.id
      origin_read_timeout = 60 # a run may take 30 seconds
    }
  }

  default_cache_behavior {
    target_origin_id         = "app"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = data.aws_cloudfront_cache_policy.none.id # pages belong to whoever signed in
    origin_request_policy_id = data.aws_cloudfront_origin_request_policy.everything.id
    compress                 = true
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = !var.site_domain_live
    acm_certificate_arn            = var.site_domain_live ? aws_acm_certificate.site[0].arn : null
    ssl_support_method             = var.site_domain_live ? "sni-only" : null
    minimum_protocol_version       = var.site_domain_live ? "TLSv1.2_2021" : null
  }
}

# The site's own address. AWS issues the certificate, free, once the record in the site_dns_records output exists.
resource "aws_acm_certificate" "site" {
  count             = var.site_domain == "" ? 0 : 1
  region            = "us-east-1" # the only region CloudFront takes certificates from
  domain_name       = var.site_domain
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}
