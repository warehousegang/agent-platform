# Who changed what in the AWS account (ADR 0032). This is about AWS itself. What agents and people do in the platform is
# in its own audit log, in the database.

locals {
  audit     = var.audit_trail ? 1 : 0
  trail_arn = "arn:aws:cloudtrail:${var.region}:${var.aws_account_id}:trail/${var.name}" # the bucket has to name it first
}

resource "aws_s3_bucket" "audit" { # Terraform refuses to delete it while it holds records
  count  = local.audit
  bucket = "${var.name}-audit-${var.aws_account_id}"

  force_destroy = false
}

resource "aws_s3_bucket_public_access_block" "audit" {
  count                   = local.audit
  bucket                  = aws_s3_bucket.audit[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "audit" {
  count  = local.audit
  bucket = aws_s3_bucket.audit[0].id

  rule {
    id     = "delete-after-a-year"
    status = "Enabled"
    filter {}
    expiration {
      days = 365
    }
  }
}

resource "aws_s3_bucket_policy" "audit" {
  count  = local.audit
  bucket = aws_s3_bucket.audit[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "TheTrailChecksTheBucket"
        Effect    = "Allow"
        Principal = { Service = "cloudtrail.amazonaws.com" }
        Action    = "s3:GetBucketAcl"
        Resource  = aws_s3_bucket.audit[0].arn
        Condition = { StringEquals = { "aws:SourceArn" = local.trail_arn } }
      },
      {
        Sid       = "OnlyOurTrailWrites"
        Effect    = "Allow"
        Principal = { Service = "cloudtrail.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.audit[0].arn}/AWSLogs/${var.aws_account_id}/*"
        Condition = { StringEquals = { "aws:SourceArn" = local.trail_arn, "s3:x-amz-acl" = "bucket-owner-full-control" } }
      },
      {
        Sid       = "EncryptedConnectionsOnly"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.audit[0].arn, "${aws_s3_bucket.audit[0].arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      },
    ]
  })
  depends_on = [aws_s3_bucket_public_access_block.audit]
}

resource "aws_cloudtrail" "account" {
  count                         = local.audit
  name                          = var.name
  s3_bucket_name                = aws_s3_bucket.audit[0].id
  is_multi_region_trail         = true
  include_global_service_events = true # sign-ins and permissions
  enable_logging                = true
  enable_log_file_validation    = true # shows whether a record was changed or removed afterwards

  depends_on = [aws_s3_bucket_policy.audit]
}
