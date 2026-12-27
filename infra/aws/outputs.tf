output "url" {
  value = local.public_url
}

output "image_repository" {
  value = aws_ecr_repository.app.repository_url
}
