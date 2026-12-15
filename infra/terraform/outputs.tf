output "api_url" {
  value = local.base_url
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "media_bucket" {
  value = aws_s3_bucket.media.bucket
}

output "app_secret_name" {
  description = "Fill integration keys here in the AWS console (Secrets Manager), then redeploy the service"
  value       = aws_secretsmanager_secret.app.name
}

output "ecs_cluster" {
  value = aws_ecs_cluster.main.name
}

output "ecs_service" {
  value = aws_ecs_service.api.name
}

output "log_group" {
  value = aws_cloudwatch_log_group.app.name
}

output "api_key" {
  description = "Initial X-API-Key for the internal API (stored in the app secret)"
  value       = random_password.api_key.result
  sensitive   = true
}
