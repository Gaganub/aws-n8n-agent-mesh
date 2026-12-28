output "alb_dns_name" {
  description = "Public DNS name of the load balancer (point n8n at http(s)://this)."
  value       = aws_lb.main.dns_name
}

output "ecs_cluster_name" {
  description = "ECS cluster running the worker."
  value       = aws_ecs_cluster.main.name
}

output "task_definition_family" {
  description = "Family the deploy workflow registers a new revision of."
  value       = aws_ecs_task_definition.worker.family
}

output "ecr_repository_url" {
  description = "Repository the CI job pushes the worker image to."
  value       = aws_ecr_repository.worker.repository_url
}

output "redis_endpoint" {
  description = "ElastiCache Redis endpoint (already wired into REDIS_URL)."
  value       = aws_elasticache_cluster.main.cache_nodes[0].address
  sensitive   = false
}

output "deploy_role_arn" {
  description = "Role GitHub Actions assumes via OIDC (set as AWS_DEPLOY_ROLE_ARN in the workflow)."
  value       = aws_iam_role.deploy.arn
}
