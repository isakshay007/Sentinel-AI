variable "project_id" {
  description = "GCP project that runs Sentinel AI v2."
  type        = string
}

variable "region" {
  description = "Region for the guard function and the state bucket (free-tier storage region)."
  type        = string
  default     = "us-central1"
}

variable "billing_account" {
  description = "Billing account ID that holds the credit, e.g. 012345-6789AB-CDEF01."
  type        = string
}

variable "billing_admin" {
  description = "Google login (email) that administers the billing account; creates the budget."
  type        = string
}

variable "billing_access_token" {
  description = "OAuth token for billing_admin: gcloud auth print-access-token --account=<billing_admin>."
  type        = string
  sensitive   = true
}

variable "budget_usd" {
  description = "Credit available to spend. Alerts are percentages of this."
  type        = number
  default     = 50
}

variable "cut_off_usd" {
  description = "Spend at which billing is unlinked. Kept below budget_usd because billing data lags."
  type        = number
  default     = 45

  validation {
    condition     = var.cut_off_usd > 0
    error_message = "cut_off_usd must be positive."
  }
}

variable "alert_thresholds" {
  description = "Fractions of budget_usd that send an alert email."
  type        = list(number)
  default     = [0.25, 0.5, 0.75, 0.9, 1.0]
}

variable "window_max_hours" {
  description = "A GKE cluster older than this is deleted by the window reaper (a forgotten window)."
  type        = number
  default     = 10
}
