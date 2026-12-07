variable "environment" {
  description = "staging or prod; must equal the Terraform workspace"
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod."
  }
}

variable "project_id" {
  description = "Google Cloud project id"
  type        = string
}

variable "name" {
  type    = string
  default = "hr-assistant"
}

variable "region" {
  type    = string
  default = "asia-southeast1"
}

variable "deploy_app" {
  description = "false: only the foundation (network, data stores, registry, secrets)"
  type        = bool
  default     = false
}

variable "image" {
  description = "Full image reference in Artifact Registry (set by the deploy tool)"
  type        = string
  default     = ""
}

variable "domain_name" {
  description = "Custom domain mapped to the service (optional; empty: the run.app address)"
  type        = string
  default     = ""
}

variable "public_access" {
  description = "Allow unauthenticated requests at the platform level (the app signs users in)"
  type        = bool
  default     = true
}

variable "subnet_cidr" {
  type    = string
  default = "10.60.0.0/24"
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
  type    = string
  default = "1"
}

variable "memory" {
  type    = string
  default = "2Gi"
}

variable "database_tier" {
  type    = string
  default = "db-custom-1-3840"
}

variable "redis_memory_gb" {
  type    = number
  default = 1
}

variable "external_secrets" {
  description = "Provider keys the operator supplies (deploy ... secrets); each must get a value"
  type        = list(string)
  default     = ["JINA_API_KEY", "QDRANT_URL", "QDRANT_API_KEY", "GROQ_API_KEY", "LOGFIRE_TOKEN"]
}

variable "extra_environment" {
  description = "Further non-secret settings from .env.example"
  type        = map(string)
  default     = {}
}

variable "enforce_workspace" {
  description = "Refuse to run outside the workspace named after the environment (off only in tests)"
  type        = bool
  default     = true
}


variable "ingress" {
  description = "Who may reach the service: INGRESS_TRAFFIC_ALL, or INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER behind your own load balancer"
  type        = string
  default     = "INGRESS_TRAFFIC_ALL"
}

variable "trusted_proxy_hops" {
  description = "Proxies that append to X-Forwarded-For: 1 for Cloud Run alone, 2 behind a global load balancer"
  type        = number
  default     = 1
}
