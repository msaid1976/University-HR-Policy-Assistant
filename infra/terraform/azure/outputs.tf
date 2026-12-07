# Read by the deploy tool (terraform output -json). No secret values.
output "environment" {
  value = var.environment
}

output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "image_repository" {
  value = "${azurerm_container_registry.app.login_server}/hr-assistant"
}

output "registry_name" {
  value = azurerm_container_registry.app.name
}

output "key_vault" {
  value = azurerm_key_vault.app.name
}

output "external_secrets" {
  value = var.external_secrets
}

output "app_url" {
  value = "https://${local.host}"
}

output "service" {
  value = var.deploy_app ? azurerm_container_app.app[0].name : ""
}

output "admin_job" {
  value = var.deploy_app ? azurerm_container_app_job.job["admin"].name : ""
}

output "database_server" {
  value = azurerm_postgresql_flexible_server.main.name
}
