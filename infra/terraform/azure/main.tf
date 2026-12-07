# HR Policy Assistant on Azure: VNet, Container Apps (revisions for blue/green) with managed
# HTTPS, PostgreSQL Flexible Server with backups, Azure Managed Redis, Container Registry and
# Key Vault.
#
# Applied in two steps (hr_assistant/deploy does both):
#   1. deploy_app=false: network, database, cache, registry and Key Vault;
#   2. secret values pushed and the image built, then deploy_app=true: the app and jobs.

terraform {
  required_version = ">= 1.9"
  required_providers {
    azurerm = { source = "hashicorp/azurerm", version = ">= 4.50, < 5.0" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
  }
  # Settings come from envs/<environment>.backend.hcl (created by "deploy ... bootstrap").
  backend "azurerm" {}
}

provider "azurerm" {
  subscription_id = var.subscription_id
  features {
    key_vault {
      purge_soft_delete_on_destroy = false
    }
  }
}

data "azurerm_client_config" "current" {}

locals {
  name              = "${var.name}-${var.environment}"
  compact           = replace("${var.name}${var.environment}", "-", "")
  prod              = var.environment == "prod"
  app_name          = substr(local.name, 0, 32)
  generated_secrets = ["DATABASE_URL", "REDIS_URL", "JWT_SECRET", "GATEWAY_USER_HASH_KEY"]
  bootstrap_secrets = ["BOOTSTRAP_ADMIN_EMAIL", "BOOTSTRAP_ADMIN_PASSWORD"]
  app_secrets       = concat(local.generated_secrets, var.external_secrets)
  # Key Vault names allow letters, digits and dashes only.
  vault_name = { for key in concat(local.app_secrets, local.bootstrap_secrets) : key => lower(replace(key, "_", "-")) }
  host       = var.domain_name != "" ? var.domain_name : "${local.app_name}.${azurerm_container_app_environment.main.default_domain}"
  environment = merge(
    {
      APP_ENV              = local.prod ? "production" : "staging"
      TRUSTED_HOSTS        = local.host
      CORS_ORIGINS         = "https://${local.host}"
      HITL_PUBLIC_BASE_URL = "https://${local.host}"
      TRUSTED_PROXY_HOPS   = "1" # the Container Apps ingress
      MEMORY_BACKEND       = "postgres"
      CACHE_BACKEND        = "redis"
      COORDINATION_BACKEND = "redis"
      ALLOW_DEV_ADMIN      = "false"
      LOGS_DIR             = "/tmp/logs"
    },
    var.extra_environment,
  )
}

resource "terraform_data" "workspace_guard" {
  lifecycle {
    precondition {
      condition     = !var.enforce_workspace || terraform.workspace == var.environment
      error_message = "Select the workspace named after the environment (terraform workspace select ${var.environment})."
    }
    precondition {
      condition     = !var.deploy_app || var.image != ""
      error_message = "deploy_app needs image."
    }
  }
}

resource "azurerm_resource_group" "main" {
  name     = "rg-${local.name}"
  location = var.location
  tags     = { app = "hr-assistant", environment = var.environment, managed-by = "terraform" }
}

resource "random_string" "suffix" {
  length  = 5
  special = false
  upper   = false
}

# ---- network ------------------------------------------------------------------------------
resource "azurerm_virtual_network" "main" {
  name                = "vnet-${local.name}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  address_space       = [var.vnet_cidr]
}

resource "azurerm_subnet" "apps" {
  name                 = "apps"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [cidrsubnet(var.vnet_cidr, 7, 0)] # /23, required by Container Apps
  delegation {
    name = "container-apps"
    service_delegation {
      name    = "Microsoft.App/environments"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

resource "azurerm_subnet" "database" {
  name                 = "database"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [cidrsubnet(var.vnet_cidr, 8, 4)]
  delegation {
    name = "postgres"
    service_delegation {
      name    = "Microsoft.DBforPostgreSQL/flexibleServers"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

resource "azurerm_subnet" "endpoints" {
  name                 = "endpoints"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [cidrsubnet(var.vnet_cidr, 8, 5)]
}

resource "azurerm_private_dns_zone" "database" {
  name                = "${local.name}.private.postgres.database.azure.com"
  resource_group_name = azurerm_resource_group.main.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "database" {
  name                  = "database"
  resource_group_name   = azurerm_resource_group.main.name
  private_dns_zone_name = azurerm_private_dns_zone.database.name
  virtual_network_id    = azurerm_virtual_network.main.id
}

# ---- data stores ----------------------------------------------------------------------------
resource "random_password" "database" {
  length  = 32
  special = false
}

resource "random_password" "jwt" {
  length  = 64
  special = false
}

resource "random_password" "user_hash" {
  length  = 64
  special = false
}

resource "azurerm_postgresql_flexible_server" "main" {
  name                          = "psql-${local.name}-${random_string.suffix.result}"
  resource_group_name           = azurerm_resource_group.main.name
  location                      = azurerm_resource_group.main.location
  version                       = "16"
  delegated_subnet_id           = azurerm_subnet.database.id
  private_dns_zone_id           = azurerm_private_dns_zone.database.id
  public_network_access_enabled = false
  administrator_login           = "hr_assistant"
  administrator_password        = random_password.database.result
  sku_name                      = var.database_sku
  storage_mb                    = 32768
  backup_retention_days         = local.prod ? 14 : 7
  geo_redundant_backup_enabled  = false # keeps backups in the chosen region
  dynamic "high_availability" {
    for_each = local.prod ? [1] : []
    content {
      mode = "ZoneRedundant"
    }
  }
  lifecycle {
    ignore_changes = [zone, high_availability[0].standby_availability_zone]
  }
  depends_on = [azurerm_private_dns_zone_virtual_network_link.database]
}

resource "azurerm_postgresql_flexible_server_database" "app" {
  name      = "hr_assistant"
  server_id = azurerm_postgresql_flexible_server.main.id
}

resource "azurerm_managed_redis" "main" {
  name                      = "redis-${local.name}-${random_string.suffix.result}"
  resource_group_name       = azurerm_resource_group.main.name
  location                  = azurerm_resource_group.main.location
  sku_name                  = var.redis_sku
  high_availability_enabled = local.prod
  public_network_access     = "Disabled"
  default_database {
    access_keys_authentication_enabled = true
    client_protocol                    = "Encrypted"
    clustering_policy                  = "NoCluster"
    eviction_policy                    = "VolatileLRU" # the knowledge-base version key has no expiry
  }
}

resource "azurerm_private_dns_zone" "redis" {
  name                = "privatelink.redis.azure.net"
  resource_group_name = azurerm_resource_group.main.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "redis" {
  name                  = "redis"
  resource_group_name   = azurerm_resource_group.main.name
  private_dns_zone_name = azurerm_private_dns_zone.redis.name
  virtual_network_id    = azurerm_virtual_network.main.id
}

resource "azurerm_private_endpoint" "redis" {
  name                = "pe-redis-${local.name}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  subnet_id           = azurerm_subnet.endpoints.id
  private_service_connection {
    name                           = "redis"
    private_connection_resource_id = azurerm_managed_redis.main.id
    subresource_names              = ["redisEnterprise"]
    is_manual_connection           = false
  }
  private_dns_zone_group {
    name                 = "redis"
    private_dns_zone_ids = [azurerm_private_dns_zone.redis.id]
  }
}

# ---- registry, identity and secrets -------------------------------------------------------
resource "azurerm_container_registry" "app" {
  name                = substr("cr${local.compact}${random_string.suffix.result}", 0, 50)
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  sku                 = local.prod ? "Standard" : "Basic"
  admin_enabled       = false
}

resource "azurerm_user_assigned_identity" "app" {
  name                = "id-${local.name}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
}

resource "azurerm_role_assignment" "pull" {
  scope                = azurerm_container_registry.app.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "azurerm_key_vault" "app" {
  name                       = "kv-${substr(local.compact, 0, 14)}-${random_string.suffix.result}"
  resource_group_name        = azurerm_resource_group.main.name
  location                   = azurerm_resource_group.main.location
  tenant_id                  = data.azurerm_client_config.current.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
  purge_protection_enabled   = local.prod
  soft_delete_retention_days = local.prod ? 30 : 7
}

# Whoever runs Terraform and the deploy tool writes secrets; the app only reads them.
resource "azurerm_role_assignment" "operator_secrets" {
  scope                = azurerm_key_vault.app.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_role_assignment" "app_secrets" {
  scope                = azurerm_key_vault.app.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
}

resource "azurerm_key_vault_secret" "generated" {
  for_each     = toset(local.generated_secrets)
  name         = local.vault_name[each.key]
  key_vault_id = azurerm_key_vault.app.id
  value = {
    DATABASE_URL          = "postgresql://hr_assistant:${random_password.database.result}@${azurerm_postgresql_flexible_server.main.fqdn}:5432/hr_assistant?sslmode=require"
    REDIS_URL             = "rediss://:${urlencode(azurerm_managed_redis.main.default_database[0].primary_access_key)}@${azurerm_managed_redis.main.hostname}:10000/0"
    JWT_SECRET            = random_password.jwt.result
    GATEWAY_USER_HASH_KEY = random_password.user_hash.result
  }[each.key]
  depends_on = [azurerm_role_assignment.operator_secrets]
}

# ---- application ------------------------------------------------------------------------------
resource "azurerm_log_analytics_workspace" "main" {
  name                = "log-${local.name}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  sku                 = "PerGB2018"
  retention_in_days   = var.log_retention_days
}

resource "azurerm_container_app_environment" "main" {
  name                       = "cae-${local.name}"
  resource_group_name        = azurerm_resource_group.main.name
  location                   = azurerm_resource_group.main.location
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main.id
  infrastructure_subnet_id   = azurerm_subnet.apps.id
  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }
  lifecycle {
    ignore_changes = [infrastructure_resource_group_name]
  }
}

resource "azurerm_container_app" "app" {
  count                        = var.deploy_app ? 1 : 0
  name                         = local.app_name
  resource_group_name          = azurerm_resource_group.main.name
  container_app_environment_id = azurerm_container_app_environment.main.id
  revision_mode                = "Multiple" # the old revision keeps serving until the new one passes

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }

  registry {
    server   = azurerm_container_registry.app.login_server
    identity = azurerm_user_assigned_identity.app.id
  }

  dynamic "secret" {
    for_each = toset(local.app_secrets)
    content {
      name                = local.vault_name[secret.key]
      key_vault_secret_id = "${azurerm_key_vault.app.vault_uri}secrets/${local.vault_name[secret.key]}"
      identity            = azurerm_user_assigned_identity.app.id
    }
  }

  ingress {
    external_enabled           = true
    target_port                = 8080
    transport                  = "auto"
    allow_insecure_connections = false
    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    min_replicas = var.min_instances
    max_replicas = var.max_instances

    container {
      name   = "app"
      image  = var.image
      cpu    = var.cpu
      memory = var.memory

      dynamic "env" {
        for_each = local.environment
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = toset(local.app_secrets)
        content {
          name        = env.key
          secret_name = local.vault_name[env.key]
        }
      }

      startup_probe {
        transport               = "HTTP"
        port                    = 8080
        path                    = "/api/health"
        interval_seconds        = 10
        failure_count_threshold = 30
      }
      liveness_probe {
        transport = "HTTP"
        port      = 8080
        path      = "/api/health"
      }
      readiness_probe {
        transport = "HTTP"
        port      = 8080
        path      = "/api/health"
      }
    }

    http_scale_rule {
      name                = "http"
      concurrent_requests = "20"
    }
  }

  # Releases (image, revision, traffic) are made by "deploy ... release".
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].revision_suffix, ingress[0].traffic_weight, tags]
  }

  depends_on = [azurerm_role_assignment.pull, azurerm_role_assignment.app_secrets, azurerm_key_vault_secret.generated]
}

# One-off job: the first administrator (started by "deploy ... admin"). And the daily retention job.
resource "azurerm_container_app_job" "job" {
  for_each = var.deploy_app ? {
    admin     = { command = ["python", "-m", "hr_assistant.scripts.create_admin", "--from-env"], secrets = concat(local.app_secrets, local.bootstrap_secrets) }
    retention = { command = ["python", "-m", "hr_assistant.scripts.retention_job", "--apply"], secrets = local.app_secrets }
  } : {}

  name                         = substr("${each.key}-${local.name}", 0, 32)
  resource_group_name          = azurerm_resource_group.main.name
  location                     = azurerm_resource_group.main.location
  container_app_environment_id = azurerm_container_app_environment.main.id
  replica_timeout_in_seconds   = 1800

  dynamic "manual_trigger_config" {
    for_each = each.key == "admin" ? [1] : []
    content {
      parallelism = 1
    }
  }
  dynamic "schedule_trigger_config" {
    for_each = each.key == "retention" ? [1] : []
    content {
      cron_expression = "0 18 * * *"
      parallelism     = 1
    }
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.app.id]
  }
  registry {
    server   = azurerm_container_registry.app.login_server
    identity = azurerm_user_assigned_identity.app.id
  }
  dynamic "secret" {
    for_each = toset(each.value.secrets)
    content {
      name                = local.vault_name[secret.key]
      key_vault_secret_id = "${azurerm_key_vault.app.vault_uri}secrets/${local.vault_name[secret.key]}"
      identity            = azurerm_user_assigned_identity.app.id
    }
  }
  template {
    container {
      name    = "job"
      image   = var.image
      command = each.value.command
      cpu     = var.cpu
      memory  = var.memory
      dynamic "env" {
        for_each = local.environment
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = toset(each.value.secrets)
        content {
          name        = env.key
          secret_name = local.vault_name[env.key]
        }
      }
    }
  }
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
  depends_on = [azurerm_role_assignment.pull, azurerm_role_assignment.app_secrets, azurerm_key_vault_secret.generated]
}
