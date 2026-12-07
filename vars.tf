variable "monitoring_folder_id" {
  type        = string
  description = "Folder ID for the function, dashboards and Monium project folder__<folder_id>"
}

variable "monitoring_organization_id" {
  type        = string
  description = "Organization ID for quota collection"
}

variable "monitoring_billing_account_id" {
  type        = string
  description = "Comma-separated billing account IDs; empty string disables billing quota collection"
  default     = ""
}

variable "monium_cluster" {
  type        = string
  description = "Monium cluster for quota metrics"
  default     = "default"

  validation {
    condition     = can(regex("^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", var.monium_cluster))
    error_message = "Use letters, digits, dots, underscores or hyphens; start with a letter or digit."
  }
}

variable "monium_service" {
  type        = string
  description = "Monium service for quota metrics (also used by all dashboard queries)"
  default     = "quota-monitor"

  validation {
    condition     = can(regex("^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", var.monium_service))
    error_message = "Use letters, digits, dots, underscores or hyphens; start with a letter or digit."
  }
}

variable "monium_api_key_secret_id" {
  type        = string
  description = "Optional existing Lockbox secret ID. When omitted, Terraform creates the secret and the API key."
  default     = null
}

variable "monium_api_key_secret_entry" {
  type        = string
  description = "Entry name in the current Lockbox secret version containing the raw Monium API key"
  default     = "MONIUM_API_KEY"
}
