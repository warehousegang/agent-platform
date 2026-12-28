output "url" {
  value = local.public_url
}

output "site_dns_records" {
  description = "For site_domain. The first proves to AWS that the domain is yours, the second points it at the site."
  value = var.site_domain == "" ? [] : concat(
    [for o in aws_acm_certificate.site[0].domain_validation_options :
    { type = o.resource_record_type, name = trimsuffix(o.resource_record_name, "."), value = trimsuffix(o.resource_record_value, ".") }],
    [{ type = "CNAME", name = var.site_domain, value = aws_cloudfront_distribution.main.domain_name }],
  )
}

output "image_repository" {
  value = aws_ecr_repository.app.repository_url
}

output "mail_dns_records" {
  description = "Add these where the domain's DNS is managed. All are under mail_domain, so the domain's own mail isn't touched."
  value = var.mail_domain == "" ? [] : concat(
    [{ type = "MX", name = var.mail_domain, value = "10 inbound-smtp.${var.region}.amazonaws.com" }],
    [for t in aws_ses_domain_dkim.mail[0].dkim_tokens :
    { type = "CNAME", name = "${t}._domainkey.${var.mail_domain}", value = "${t}.dkim.amazonses.com" }],
  )
}

output "release_role" {
  description = "For the AWS_RELEASE_ROLE secret in the GitHub repository."
  value       = one(aws_iam_role.release[*].arn)
}
