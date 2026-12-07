variable "environment" {
  description = "staging or prod; must equal the Terraform workspace"
  type        = string
  validation {
    condition     = contains(["staging", "prod"], var.environment)
    error_message = "environment must be staging or prod."
  }
}

variable "subscription_id" {
  description = "Azure subscription id"
  type        = string
}

variable "name" {
  type    = string
  default = "hr-assistant"
}

variable "location" {
  type    = string
  default = "southeastasia"
}

variable "deploy_app" {
  description = "false: only the foundation (network, data stores, registry, Key Vault)"
  type        = bool
  default     = false
}

variable "image" {
  description = "Full image reference in the container registry (set by the deploy tool)"
  type        = string
  default     = ""
}

variable "domain_name" {
  description = "Custom domain bound to the app (optional; empty: the Container Apps address)"
  type        = string
  default     = ""
}

variable "vnet_cidr" {
  type    = string
  default = "10.50.0.0/16"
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
  default = 1
}

variable "memory" {
  type    = string
  default = "2Gi"
}

variable "database_sku" {
  description = "Zone-redundant production needs a General Purpose SKU, e.g. GP_Standard_D2ds_v5"
  type        = string
  default     = "B_Standard_B2s"
}

variable "redis_sku" {
  type    = string
  default = "Balanced_B0"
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
  description = "Further non-secret settings from .env.example"
  type        = map(string)
  default     = {}
}

variable "enforce_workspace" {
  description = "Refuse to run outside the workspace named after the environment (off only in tests)"
  type        = bool
  default     = true
}

