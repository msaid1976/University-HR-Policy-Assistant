variable "environment" {
  description = "staging or prod; must equal the Terraform workspace"
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod."
  }
}

variable "name" {
  type    = string
  default = "hr-assistant"
}

variable "region" {
  type    = string
  default = "ap-southeast-1"
}

variable "deploy_app" {
  description = "false: only the foundation (network, data stores, registry, secrets)"
  type        = bool
  default     = false
}

variable "image" {
  description = "Full image reference in the ECR repository (set by the deploy tool)"
  type        = string
  default     = ""
}

variable "domain_name" {
  description = "Public host name of the app, for example hr.example.com"
  type        = string
  default     = ""
}

variable "certificate_arn" {
  description = "ACM certificate for domain_name, in the same region"
  type        = string
  default     = ""
}

variable "route53_zone_id" {
  description = "Optional: create the DNS record in this Route 53 zone"
  type        = string
  default     = ""
}

variable "allowed_cidr" {
  description = "Who may reach the load balancer (an office range, or 0.0.0.0/0)"
  type        = string
  default     = "0.0.0.0/0"
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "min_instances" {
  type    = number
  default = 2
  validation {
    condition     = var.min_instances >= 2
    error_message = "At least 2 instances."
  }
}

variable "max_instances" {
  type    = number
  default = 4
}

variable "cpu" {
  type    = number
  default = 1024
}

variable "memory" {
  type    = number
  default = 2048
}

variable "database_instance_class" {
  type    = string
  default = "db.t4g.small"
}

variable "redis_node_type" {
  type    = string
  default = "cache.t4g.small"
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "external_secrets" {
  description = "Provider keys the operator supplies (deploy ... secrets); each must get a value"
  type        = list(string)
  default     = ["JINA_API_KEY", "QDRANT_URL", "QDRANT_API_KEY", "GROQ_API_KEY", "LOGFIRE_TOKEN"]
}

variable "extra_environment" {
  description = "Further non-secret settings from .env.example, for example SUPPORT_CONTACT"
  type        = map(string)
  default     = {}
}

variable "enforce_workspace" {
  description = "Refuse to run outside the workspace named after the environment (off only in tests)"
  type        = bool
  default     = true
}
