# Environment layer (ADR-0003). Everything except the cluster is free to keep and stays up; the cluster
# exists only while var.cluster is true. Use up.sh / down.sh rather than calling terraform directly.

locals {
  services = [
    "aiplatform.googleapis.com", # Gemini for the agents (ADR-0006); billed per token, nothing while idle
    "artifactregistry.googleapis.com",
    "compute.googleapis.com",
    "cloudtrace.googleapis.com",
    "container.googleapis.com",
    "iamcredentials.googleapis.com", # CI's federated tokens (P2-T7)
    "iap.googleapis.com",            # the console's login (P2-T8)
    "monitoring.googleapis.com",
    "secretmanager.googleapis.com",
    "sts.googleapis.com", # GitHub OIDC → Google token exchange (P2-T7)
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

# The console's IAP OAuth client (P2-T8). Google no longer lets tools create one: the owner creates it in the
# Cloud Console and adds its id and secret as versions by hand (docs/v2/tasks/P2-T8.md). Never in Terraform.
resource "google_secret_manager_secret" "iap_client" {
  for_each  = toset(["iap-client-id", "iap-client-secret"])
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.enabled]
}

# --- Node identity: least privilege instead of the Compute default (Editor) service account -------

resource "google_service_account" "nodes" {
  account_id   = "gke-nodes"
  display_name = "GKE nodes"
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

# --- Sentinel's identity on Google Cloud (P2-T7): the backend pod acts as this account through Workload
# Identity (Kubernetes service account sentinel/sentinel, deploy/helm/sentinel). Reads telemetry, calls Gemini;
# writes nothing. Always on and free; the binding is unused while no cluster exists.

resource "google_service_account" "agents" {
  account_id   = "sentinel-agents"
  display_name = "Sentinel agents (backend pod)"
}

resource "google_project_iam_member" "agents" {
  for_each = toset([
    "roles/monitoring.viewer", # Managed Prometheus queries
    "roles/logging.viewer",    # Cloud Logging search
    "roles/aiplatform.user",   # Gemini on Vertex AI (ADR-0006)
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.agents.email}"
}

resource "google_service_account_iam_member" "agents_workload_identity" {
  service_account_id = google_service_account.agents.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[sentinel/sentinel]"
}

# --- CI pushes images without a key (P2-T7): GitHub's OIDC token for a push to main of this repository is
# exchanged for a short-lived token of ci-images, which can only write to the sentinel repository. Free.

resource "google_iam_workload_identity_pool" "github" {
  workload_identity_pool_id = "github"
  display_name              = "GitHub Actions"
  depends_on                = [google_project_service.enabled]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.github.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-actions"
  display_name                       = "GitHub Actions"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository"    = "assertion.repository"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.ref"           = "assertion.ref"
    "attribute.event_name"    = "assertion.event_name"
  }
  # Pull requests (ref refs/pull/...), other branches, forks and other repositories get no token at all.
  attribute_condition = join(" && ", [
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.event_name == 'push'",
  ])
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "ci_images" {
  account_id   = "ci-images"
  display_name = "CI image pushes (GitHub Actions on main)"
}

resource "google_artifact_registry_repository_iam_member" "ci_images" {
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.ci_images.email}"
}

resource "google_service_account_iam_member" "ci_images_federation" {
  service_account_id = google_service_account.ci_images.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github.name}/attribute.repository_id/${var.github_repository_id}"
}

# --- The console's address and who may open it (P2-T8). The address exists only during a window: a reserved
# IP kept between windows costs about $7 a month. IAP admits only var.iap_user (the owner, from up.sh).

resource "google_compute_global_address" "console" {
  count      = var.cluster ? 1 : 0
  name       = "sentinel-console"
  labels     = { window = "true" } # the window reaper releases it if a window is never closed
  depends_on = [google_project_service.enabled]
}

# TLS 1.2 or newer with modern ciphers on the console's load balancer (the chart's FrontendConfig). Free.
resource "google_compute_ssl_policy" "console" {
  name            = "sentinel-modern-tls"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
  depends_on      = [google_project_service.enabled]
}

resource "google_iap_web_iam_member" "console" {
  count      = var.iap_user == "" ? 0 : 1
  project    = var.project_id
  role       = "roles/iap.httpsResourceAccessor"
  member     = "user:${var.iap_user}"
  depends_on = [google_project_service.enabled]
}

# --- Cluster: only during a work window (ADR-0004: Standard, zonal, one Spot node) -------------------

resource "google_container_cluster" "sentinel" {
  count = var.cluster ? 1 : 0

  name                = var.cluster_name
  location            = var.zone # zonal: the one cluster whose fee GKE's free tier covers
  deletion_protection = false    # down.sh must be able to remove it

  network    = google_compute_network.sentinel.id
  subnetwork = google_compute_subnetwork.sentinel.id

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  release_channel {
    channel = "REGULAR"
  }

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  monitoring_config {
    enable_components = ["SYSTEM_COMPONENTS"]
    managed_prometheus {
      enabled = false # P2-T4 turns this on with the collector's Google Cloud exporters
    }
  }

  # GKE always creates a default pool; it is deleted right away in favour of the Spot pool below.
  remove_default_node_pool = true
  initial_node_count       = 1
  node_config {
    machine_type    = "e2-small"
    spot            = true
    disk_size_gb    = 20
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  # node_config describes only the deleted default pool; afterwards GKE reports the Spot pool's values, and
  # without this a second apply tries to "update" a pool that no longer exists.
  lifecycle {
    ignore_changes = [node_config]
  }

  depends_on = [google_project_iam_member.nodes]
}

resource "google_container_node_pool" "spot" {
  count = var.cluster ? 1 : 0

  name       = "spot"
  cluster    = google_container_cluster.sentinel[0].id
  location   = var.zone
  node_count = var.node_count

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type    = var.machine_type
    spot            = true
    image_type      = "COS_CONTAINERD"
    disk_type       = "pd-balanced"
    disk_size_gb    = 30
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }
  }
}
