# Environment layer (ADR-0003). Everything except the cluster is free to keep and stays up; the cluster
# exists only while var.cluster is true. Use up.sh / down.sh rather than calling terraform directly.

locals {
  services = [
    "artifactregistry.googleapis.com",
    "compute.googleapis.com",
    "container.googleapis.com",
    "secretmanager.googleapis.com",
  ]
}

resource "google_project_service" "enabled" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

# --- Network (no charge for a VPC or subnet) ---------------------------------------------------

resource "google_compute_network" "sentinel" {
  name                    = "sentinel"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.enabled]
}

resource "google_compute_subnetwork" "sentinel" {
  name                     = "sentinel-${var.region}"
  network                  = google_compute_network.sentinel.id
  region                   = var.region
  ip_cidr_range            = "10.10.0.0/20"
  private_ip_google_access = true

  secondary_ip_range {
    range_name    = "pods"
    ip_cidr_range = "10.20.0.0/16"
  }

  secondary_ip_range {
    range_name    = "services"
    ip_cidr_range = "10.30.0.0/20"
  }
}

# --- Images ------------------------------------------------------------------------------------

resource "google_artifact_registry_repository" "images" {
  repository_id = "sentinel"
  location      = var.region
  format        = "DOCKER"
  description   = "Sentinel images. Old versions are cleaned up to stay inside the 0.5 GB free tier."

  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 3
    }
  }

  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      tag_state  = "ANY"
      older_than = "86400s"
    }
  }

  depends_on = [google_project_service.enabled]
}

# --- Secrets (first 6 active versions are free) -------------------------------------------------

resource "random_password" "db" {
  length  = 32
  special = false
}

resource "google_secret_manager_secret" "db_password" {
  secret_id = "db-password"
  replication {
    auto {}
  }
  depends_on = [google_project_service.enabled]
}

resource "google_secret_manager_secret_version" "db_password" {
  secret      = google_secret_manager_secret.db_password.id
  secret_data = random_password.db.result
}

# Value added by hand in P2-T6 (gcloud secrets versions add gemini-api-key --data-file=-); never in Terraform.
resource "google_secret_manager_secret" "gemini_api_key" {
  secret_id = "gemini-api-key"
  replication {
    auto {}
  }
  depends_on = [google_project_service.enabled]
}

# --- Node identity: least privilege instead of the Compute default (Editor) service account -------

resource "google_service_account" "nodes" {
  account_id   = "gke-nodes"
  display_name = "GKE Autopilot nodes"
}

resource "google_project_iam_member" "nodes" {
  for_each = toset([
    "roles/artifactregistry.reader",
    "roles/autoscaling.metricsWriter",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/monitoring.viewer",
    "roles/stackdriver.resourceMetadata.writer",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.nodes.email}"
}

# --- Cluster: only during a work window ----------------------------------------------------------

resource "google_container_cluster" "sentinel" {
  count = var.cluster ? 1 : 0

  name                = var.cluster_name
  location            = var.region
  enable_autopilot    = true
  deletion_protection = false # down.sh must be able to remove it

  network    = google_compute_network.sentinel.id
  subnetwork = google_compute_subnetwork.sentinel.id

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  release_channel {
    channel = "REGULAR"
  }

  cluster_autoscaling {
    auto_provisioning_defaults {
      service_account = google_service_account.nodes.email
      oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    }
  }

  depends_on = [google_project_iam_member.nodes]
}
