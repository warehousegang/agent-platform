output "url" {
  value = local.public_url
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
