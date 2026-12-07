# Offline plan checks with a mocked provider: no Google Cloud project or credentials are used.
mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123456789012" }
  }
}
mock_provider "random" {}

variables {
  project_id        = "test-project"
  enforce_workspace = false
}

run "foundation_only" {
  command = plan
  variables {
    environment = "staging"
  }
  assert {
    condition     = length(google_cloud_run_v2_service.app) == 0 && length(google_cloud_run_v2_job.job) == 0
    error_message = "The foundation must not create the service or its jobs."
  }
  assert {
    condition     = google_sql_database_instance.main.settings[0].ip_configuration[0].ipv4_enabled == false && google_redis_instance.main.auth_enabled
    error_message = "Data stores are private and authenticated."
  }
}

run "production_service" {
  command = plan
  variables {
    environment = "prod"
    deploy_app  = true
    image       = "asia-southeast1-docker.pkg.dev/test-project/hr/hr-assistant:abc"
    domain_name = "hr.example.com"
  }
  assert {
    condition     = google_cloud_run_v2_service.app[0].template[0].scaling[0].min_instance_count >= 2
    error_message = "At least two instances."
  }
  assert {
    condition     = google_sql_database_instance.main.settings[0].availability_type == "REGIONAL" && google_sql_database_instance.main.settings[0].backup_configuration[0].point_in_time_recovery_enabled && google_sql_database_instance.main.deletion_protection
    error_message = "Production database: two zones, recovery, protected."
  }
  assert {
    condition     = local.environment.APP_ENV == "production" && local.environment.ALLOW_DEV_ADMIN == "false" && startswith(local.environment.TRUSTED_HOSTS, "hr.example.com,")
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
