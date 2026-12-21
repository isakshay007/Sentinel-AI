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
