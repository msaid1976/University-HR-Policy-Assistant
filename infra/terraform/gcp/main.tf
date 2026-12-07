# HR Policy Assistant on Google Cloud: VPC, Cloud Run (revisions for blue/green) with managed
# HTTPS, Cloud SQL for PostgreSQL with backups and point-in-time recovery, Memorystore for
# Redis, Artifact Registry and Secret Manager.
#
# Applied in two steps (hr_assistant/deploy does both):
#   1. deploy_app=false: network, database, cache, registry and the secret containers;
#   2. secret values pushed and the image built, then deploy_app=true: the service and jobs.

terraform {
  required_version = ">= 1.9"
  required_providers {
    google = { source = "hashicorp/google", version = ">= 6.20, < 8.0" }
    random = { source = "hashicorp/random", version = "~> 3.6" }
  }
  # Settings come from envs/<environment>.backend.hcl (created by "deploy ... bootstrap").
  backend "gcs" {}
}

provider "google" {
  project = var.project_id
  region  = var.region
  default_labels = {
    app         = "hr-assistant"
    environment = var.environment
    managed-by  = "terraform"
  }
}

data "google_project" "current" {
  project_id = var.project_id
}

locals {
  name              = "${var.name}-${var.environment}"
  prod              = var.environment == "prod"
  generated_secrets = ["DATABASE_URL", "REDIS_URL", "JWT_SECRET", "GATEWAY_USER_HASH_KEY"]
  bootstrap_secrets = ["BOOTSTRAP_ADMIN_EMAIL", "BOOTSTRAP_ADMIN_PASSWORD"]
  app_secrets       = concat(local.generated_secrets, var.external_secrets)
  all_secrets       = concat(local.app_secrets, local.bootstrap_secrets)
  # RELEASE_HISTORY is not given to the app: the deploy tool records good releases in it.
  secret_names = concat(local.all_secrets, ["RELEASE_HISTORY"])
  secret_ids   = { for key in local.secret_names : key => "${local.name}-${key}" }
  run_host     = "${local.name}-${data.google_project.current.number}.${var.region}.run.app"
  host         = var.domain_name != "" ? var.domain_name : local.run_host
  environment = merge(
    {
      APP_ENV              = local.prod ? "production" : "staging"
      TRUSTED_HOSTS        = join(",", distinct([local.host, local.run_host]))
      CORS_ORIGINS         = "https://${local.host}"
      HITL_PUBLIC_BASE_URL = "https://${local.host}"
      # 1: the Cloud Run front end. Behind your own global load balancer: 2 (see ingress).
      TRUSTED_PROXY_HOPS   = tostring(var.trusted_proxy_hops)
      MEMORY_BACKEND       = "postgres"
      CACHE_BACKEND        = "redis"
      COORDINATION_BACKEND = "redis"
      ALLOW_DEV_ADMIN      = "false"
      LOGS_DIR             = "/tmp/logs"
    },
    var.extra_environment,
  )
  services = [
    "artifactregistry.googleapis.com", "cloudscheduler.googleapis.com", "compute.googleapis.com",
    "iam.googleapis.com", "redis.googleapis.com", "run.googleapis.com", "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com", "sqladmin.googleapis.com",
  ]
}

resource "terraform_data" "workspace_guard" {
  lifecycle {
    precondition {
      condition     = !var.enforce_workspace || terraform.workspace == var.environment
      error_message = "Select the workspace named after the environment (terraform workspace select ${var.environment})."
    }
    precondition {
      condition     = var.trusted_proxy_hops == 1 || var.ingress == "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
      error_message = "More than one proxy hop needs ingress INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER, or callers can forge their address through the run.app URL."
    }
    precondition {
      condition     = !var.deploy_app || var.image != ""
      error_message = "deploy_app needs image."
    }
  }
}

resource "google_project_service" "required" {
  for_each           = toset(local.services)
  service            = each.key
  disable_on_destroy = false
}

# ---- network ------------------------------------------------------------------------------
resource "google_compute_network" "main" {
  name                    = local.name
  auto_create_subnetworks = false
  depends_on              = [google_project_service.required]
}

resource "google_compute_subnetwork" "app" {
  name                     = "${local.name}-app"
  network                  = google_compute_network.main.id
  region                   = var.region
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_global_address" "services" {
  name          = "${local.name}-services"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 20
  network       = google_compute_network.main.id
}

resource "google_service_networking_connection" "services" {
  network                 = google_compute_network.main.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.services.name]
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

resource "random_string" "suffix" {
  length  = 5
  special = false
  upper   = false
}

resource "google_sql_database_instance" "main" {
  name                = "${local.name}-${random_string.suffix.result}" # names stay reserved after deletion
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = local.prod
  settings {
    tier              = var.database_tier
    edition           = "ENTERPRISE"
    availability_type = local.prod ? "REGIONAL" : "ZONAL"
    disk_size         = 20
    disk_autoresize   = true
    ip_configuration {
      ipv4_enabled    = false
      private_network = google_compute_network.main.id
      ssl_mode        = "ENCRYPTED_ONLY"
    }
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
      location                       = var.region
      transaction_log_retention_days = 7
      backup_retention_settings {
        retained_backups = local.prod ? 14 : 7
      }
    }
  }
  depends_on = [google_service_networking_connection.services]
}

resource "google_sql_database" "app" {
  name     = "hr_assistant"
  instance = google_sql_database_instance.main.name
}

resource "google_sql_user" "app" {
  name     = "hr_assistant"
  instance = google_sql_database_instance.main.name
  password = random_password.database.result
}

# Reachable only inside the VPC, with a password. In-transit TLS for Memorystore needs
# Google's own CA in the client; it is left off here (see docs/deployment/gcp.md).
resource "google_redis_instance" "main" {
  name               = local.name
  region             = var.region
  tier               = local.prod ? "STANDARD_HA" : "BASIC"
  memory_size_gb     = var.redis_memory_gb
  redis_version      = "REDIS_7_2"
  authorized_network = google_compute_network.main.id
  connect_mode       = "PRIVATE_SERVICE_ACCESS"
  auth_enabled       = true
  redis_configs = {
    maxmemory-policy = "volatile-lru" # the knowledge-base version key has no expiry
  }
  depends_on = [google_service_networking_connection.services]
}

# ---- registry, identity and secrets -------------------------------------------------------
resource "google_artifact_registry_repository" "app" {
  location      = var.region
  repository_id = local.name
  format        = "DOCKER"
  docker_config {
    immutable_tags = true
  }
  depends_on = [google_project_service.required]
}

resource "google_service_account" "app" {
  account_id   = substr(local.name, 0, 30)
  display_name = "${local.name} runtime"
  depends_on   = [google_project_service.required]
}

resource "google_secret_manager_secret" "app" {
  for_each  = local.secret_ids
  secret_id = each.value
  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }
  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "app" {
  for_each  = local.secret_ids
  secret_id = google_secret_manager_secret.app[each.key].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.app.email}"
}

resource "google_secret_manager_secret_version" "generated" {
  for_each = toset(local.generated_secrets)
  secret   = google_secret_manager_secret.app[each.key].id
  secret_data = {
    DATABASE_URL          = "postgresql://hr_assistant:${random_password.database.result}@${google_sql_database_instance.main.private_ip_address}:5432/hr_assistant?sslmode=require"
    REDIS_URL             = "redis://:${urlencode(google_redis_instance.main.auth_string)}@${google_redis_instance.main.host}:${google_redis_instance.main.port}/0"
    JWT_SECRET            = random_password.jwt.result
    GATEWAY_USER_HASH_KEY = random_password.user_hash.result
  }[each.key]
}

# ---- application ------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "app" {
  count               = var.deploy_app ? 1 : 0
  name                = local.name
  location            = var.region
  ingress             = var.ingress
  deletion_protection = local.prod

  template {
    service_account                  = google_service_account.app.email
    timeout                          = "300s"
    max_instance_request_concurrency = 20
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }
    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.main.id
        subnetwork = google_compute_subnetwork.app.id
      }
    }
    containers {
      image = var.image
      ports {
        container_port = 8080
      }
      resources {
        limits            = { cpu = var.cpu, memory = var.memory }
        cpu_idle          = false # background work: HR review reminders, online evaluation
        startup_cpu_boost = true
      }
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
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.app[env.key].secret_id
              version = "latest"
            }
          }
        }
      }
      startup_probe {
        period_seconds    = 10
        failure_threshold = 30
        http_get {
          path = "/api/health"
        }
      }
      liveness_probe {
        http_get {
          path = "/api/health"
        }
      }
    }
  }

  # Releases (image, revision, traffic) are made by "deploy ... release".
  lifecycle {
    ignore_changes = [template[0].containers[0].image, template[0].revision, traffic, client, client_version]
  }

  depends_on = [google_secret_manager_secret_version.generated, google_secret_manager_secret_iam_member.app]
}

# The app authenticates its own users, so the service itself is public.
resource "google_cloud_run_v2_service_iam_member" "public" {
  count    = var.deploy_app && var.public_access ? 1 : 0
  name     = google_cloud_run_v2_service.app[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# One-off job: the first administrator (run by "deploy ... admin"). And the daily retention job.
resource "google_cloud_run_v2_job" "job" {
  for_each = var.deploy_app ? {
    admin     = { args = ["-m", "hr_assistant.scripts.create_admin", "--from-env"], secrets = local.all_secrets }
    retention = { args = ["-m", "hr_assistant.scripts.retention_job", "--apply"], secrets = local.app_secrets }
  } : {}
  name                = "${local.name}-${each.key}"
  location            = var.region
  deletion_protection = false
  template {
    template {
      service_account = google_service_account.app.email
      timeout         = "1800s"
      max_retries     = 1
      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = google_compute_network.main.id
          subnetwork = google_compute_subnetwork.app.id
        }
      }
      containers {
        image   = var.image
        command = ["python"]
        args    = each.value.args
        resources {
          limits = { cpu = var.cpu, memory = var.memory }
        }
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
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.app[env.key].secret_id
                version = "latest"
              }
            }
          }
        }
      }
    }
  }
  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }
  depends_on = [google_secret_manager_secret_version.generated, google_secret_manager_secret_iam_member.app]
}

resource "google_service_account" "scheduler" {
  account_id   = substr("${var.environment}-hr-scheduler", 0, 30)
  display_name = "${local.name} retention scheduler"
  depends_on   = [google_project_service.required]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler" {
  count    = var.deploy_app ? 1 : 0
  name     = google_cloud_run_v2_job.job["retention"].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

resource "google_cloud_scheduler_job" "retention" {
  count     = var.deploy_app ? 1 : 0
  name      = "${local.name}-retention"
  region    = var.region
  schedule  = "0 18 * * *"
  time_zone = "Etc/UTC"
  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.job["retention"].name}:run"
    oauth_token {
      service_account_email = google_service_account.scheduler.email
    }
  }
}
