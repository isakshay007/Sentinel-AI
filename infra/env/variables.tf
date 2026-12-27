variable "project_id" {
  description = "GCP project that runs Sentinel AI v2."
  type        = string
}

variable "region" {
  description = "Region for the cluster, registry and subnet."
  type        = string
  default     = "us-central1"
}

variable "cluster" {
  description = "Whether the GKE cluster exists. true during a work window (up.sh), false otherwise (down.sh)."
  type        = bool
  default     = false
}

variable "cluster_name" {
  type    = string
  default = "sentinel"
}

variable "zone" {
  description = "Zone for the cluster (zonal clusters fall in GKE's free tier)."
  type        = string
  default     = "us-central1-a"
}

variable "machine_type" {
  description = "Spot node size (ADR-0004)."
  type        = string
  default     = "e2-standard-4"
}

variable "node_count" {
  type    = number
  default = 1
}

variable "alert_email" {
  description = "Where SLO burn-rate alerts go during a window (up.sh passes GCP_OWNER). Empty: no email."
  type        = string
  default     = ""
}

variable "slos" {
  description = "Whether the SLOs and burn-rate alerts exist (needs cluster = true and the demo's metrics; up.sh sets it)."
  type        = bool
  default     = false
}

variable "sentinel_slos" {
  description = "Whether Sentinel's own SLOs and alerts exist (needs Sentinel running; up.sh and live_subset.sh set it). Without slos = true the shop's stay off: an evaluation breaks the shop on purpose."
  type        = bool
  default     = false
}

variable "github_repository" {
  description = "owner/name of the repository whose CI may push images (Workload Identity Federation)."
  type        = string
  default     = "isakshay007/Sentinel-AI"
}

variable "github_repository_id" {
  description = "Its numeric id: unlike the name, it cannot be taken over by a renamed or recreated repository."
  type        = string
  default     = "1169552283"
}

variable "iap_user" {
  description = "Google account allowed through IAP to the console (up.sh passes GCP_OWNER). Empty: nobody."
  type        = string
  default     = ""
}
