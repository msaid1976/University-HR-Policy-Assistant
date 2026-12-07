# Read by the deploy tool (terraform output -json). No secret values.
output "environment" {
  value = var.environment
}

output "region" {
  value = var.region
}

output "image_repository" {
  value = aws_ecr_repository.app.repository_url
}

output "secret_prefix" {
  value = local.name
}

output "external_secrets" {
  value = var.external_secrets
}

output "app_url" {
  value = var.domain_name != "" ? "https://${var.domain_name}" : ""
}

output "load_balancer_dns" {
  value = var.deploy_app ? aws_lb.app[0].dns_name : ""
}

output "cluster" {
  value = aws_ecs_cluster.main.name
}

output "service" {
  value = var.deploy_app ? aws_ecs_service.app[0].name : ""
}

output "admin_task" {
  value = var.deploy_app ? aws_ecs_task_definition.admin[0].family : ""
}

output "task_subnets" {
  value = aws_subnet.private[*].id
}

output "task_security_group" {
  value = aws_security_group.app.id
}

output "database_identifier" {
  value = aws_db_instance.main.identifier
}

output "database_subnet_group" {
  value = aws_db_subnet_group.main.name
}

output "database_security_group" {
  value = aws_security_group.data.id
}
