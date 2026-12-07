# Read by the deploy tool (terraform output -json). No secret values.
output "environment" {
  value = var.environment
}

output "project_id" {
  value = var.project_id
}

output "ingress" {
  value = var.ingress
}

output "region" {
  value = var.region
}

output "image_repository" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}/hr-assistant"
}

output "secret_prefix" {
  value = local.name
}

output "external_secrets" {
  value = var.external_secrets
}

output "app_url" {
  value = "https://${local.host}"
}

output "service" {
  value = var.deploy_app ? google_cloud_run_v2_service.app[0].name : ""
}

output "admin_job" {
  value = var.deploy_app ? google_cloud_run_v2_job.job["admin"].name : ""
}

output "database_instance" {
  value = google_sql_database_instance.main.name
}
