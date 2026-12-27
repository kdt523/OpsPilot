variable "region" {
  description = "AWS region."
  type        = string
  default     = "ap-south-1"
}

variable "instance_type" {
  description = "Needs at least 4 GB of memory for profile=cloud. Check the Free Tier page of your account first."
  type        = string
  default     = "t3.medium"
}

variable "profile" {
  description = "cloud, or cloud-lite for 1 GB instances (swap file, no Grafana, demos only)."
  type        = string
  default     = "cloud"
  validation {
    condition     = contains(["cloud", "cloud-lite"], var.profile)
    error_message = "The profile must be cloud or cloud-lite."
  }
}

variable "github_repo" {
  description = "owner/name of the repository that may deploy, with the exact capitalization GitHub shows."
  type        = string
  default     = "kdt523/OpsPilot"
}

variable "budget_email" {
  description = "Receives the budget alerts."
  type        = string
}

variable "budget_usd" {
  description = "Monthly budget in USD."
  type        = number
  default     = 5
}
