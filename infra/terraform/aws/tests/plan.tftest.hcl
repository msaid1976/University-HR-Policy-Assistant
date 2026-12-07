# Offline plan checks with a mocked provider: no AWS account or credentials are used.
mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["ap-southeast-1a", "ap-southeast-1b", "ap-southeast-1c"] }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}
mock_provider "random" {}

run "foundation_only" {
  command = plan
  variables {
    environment       = "staging"
    enforce_workspace = false
  }
  assert {
    condition     = length(aws_ecs_service.app) == 0 && length(aws_lb.app) == 0
    error_message = "The foundation must not create the service or the load balancer."
  }
  assert {
    condition     = aws_db_instance.main.publicly_accessible == false && aws_db_instance.main.storage_encrypted
    error_message = "The database must be private and encrypted."
  }
}

run "production_service" {
  command = plan
  variables {
    environment       = "prod"
    enforce_workspace = false
    deploy_app        = true
    image             = "123456789012.dkr.ecr.ap-southeast-1.amazonaws.com/hr-assistant-prod:abc"
    domain_name       = "hr.example.com"
    certificate_arn   = "arn:aws:acm:ap-southeast-1:123456789012:certificate/test"
  }
  assert {
    condition     = aws_ecs_service.app[0].desired_count >= 2
    error_message = "At least two instances."
  }
  assert {
    condition     = aws_ecs_service.app[0].deployment_configuration[0].strategy == "BLUE_GREEN" && aws_ecs_service.app[0].deployment_circuit_breaker[0].rollback
    error_message = "Releases are blue/green with automatic rollback."
  }
  assert {
    condition     = aws_db_instance.main.multi_az && aws_db_instance.main.backup_retention_period >= 14 && aws_db_instance.main.deletion_protection
    error_message = "Production database: two zones, backups, protected."
  }
  assert {
    condition     = local.environment.APP_ENV == "production" && local.environment.ALLOW_DEV_ADMIN == "false" && local.environment.TRUSTED_HOSTS == "hr.example.com"
    error_message = "Production settings."
  }
}

run "the_workspace_must_match" {
  command = plan
  variables {
    environment = "prod"
  }
  expect_failures = [terraform_data.workspace_guard]
}
