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
