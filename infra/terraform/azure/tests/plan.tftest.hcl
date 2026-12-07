# Offline plan checks with a mocked provider: no Azure subscription or credentials are used.
mock_provider "azurerm" {
  mock_data "azurerm_client_config" {
    defaults = {
      tenant_id = "11111111-1111-1111-1111-111111111111"
      object_id = "22222222-2222-2222-2222-222222222222"
    }
  }
}
mock_provider "random" {}

variables {
  subscription_id   = "00000000-0000-0000-0000-000000000000"
  enforce_workspace = false
}

run "foundation_only" {
  command = plan
  variables {
    environment = "staging"
  }
  assert {
    condition     = length(azurerm_container_app.app) == 0 && length(azurerm_container_app_job.job) == 0
    error_message = "The foundation must not create the app or its jobs."
  }
  assert {
    condition     = azurerm_postgresql_flexible_server.main.public_network_access_enabled == false && azurerm_managed_redis.main.public_network_access == "Disabled"
    error_message = "Data stores are private."
  }
}

run "production_app" {
  command = plan
  variables {
    environment  = "prod"
    deploy_app   = true
    image        = "example.azurecr.io/hr-assistant:abc"
    domain_name  = "hr.example.com"
    database_sku = "GP_Standard_D2ds_v5"
  }
  assert {
    condition     = azurerm_container_app.app[0].revision_mode == "Multiple" && azurerm_container_app.app[0].template[0].min_replicas >= 2
    error_message = "Blue/green revisions and at least two replicas."
  }
  assert {
    condition     = azurerm_postgresql_flexible_server.main.backup_retention_days >= 14 && azurerm_key_vault.app.purge_protection_enabled
    error_message = "Production backups and purge protection."
  }
  assert {
    condition     = local.environment.APP_ENV == "production" && local.environment.ALLOW_DEV_ADMIN == "false" && local.environment.TRUSTED_HOSTS == "hr.example.com"
    error_message = "Production settings."
  }
}

run "the_workspace_must_match" {
  command = plan
  variables {
    environment       = "prod"
    enforce_workspace = true
  }
  expect_failures = [terraform_data.workspace_guard]
}
