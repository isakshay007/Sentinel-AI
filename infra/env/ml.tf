# Phase 4 data (P4-T1, docs/ml/data.md): one BigQuery dataset that outlives every window. Free to keep: storage
# stays inside BigQuery's 10 GB free tier, exports use load jobs (free), queries scan megabytes.

resource "google_project_service" "ml" {
  for_each           = toset(["bigquery.googleapis.com", "logging.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}

resource "google_bigquery_dataset" "ml" {
  dataset_id  = "sentinel_ml"
  location    = var.region
  description = "Sentinel's training data: per-minute health metrics, demo logs, fault runs, incidents."
  depends_on  = [google_project_service.ml]
}

locals {
  metric_columns = ["up", "cpu_percent", "memory_percent", "response_time_ms", "error_rate", "restarts"]

  tables = {
    metrics = {
      description = "One row per service per minute: the Watcher's six health values (ml/export.py)."
      partition   = "ts"
      clustering  = ["service"]
      schema = concat(
        [
          { name = "ts", type = "TIMESTAMP", mode = "REQUIRED", description = "Start of the minute (UTC)" },
          { name = "service", type = "STRING", mode = "REQUIRED", description = "" },
        ],
        [for m in local.metric_columns : { name = m, type = "FLOAT", mode = "NULLABLE", description = "" }],
        [{ name = "exported_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" }],
      )
    }
    fault_events = {
      description = "Every fault injected or recovered, and the start and end of each labelled session (faults/journal.py)."
      partition   = "ts"
      clustering  = ["fault_id"]
      schema = [
        { name = "ts", type = "TIMESTAMP", mode = "REQUIRED", description = "" },
        { name = "event", type = "STRING", mode = "REQUIRED", description = "inject, recover, session_start, session_end, disruption_start or disruption_end" },
        { name = "fault_id", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "target", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "category", type = "STRING", mode = "NULLABLE", description = "Incident type the fault should produce" },
        { name = "mechanism", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "source", type = "STRING", mode = "NULLABLE", description = "cli, live_eval, console, collector, backfill, eval" },
        { name = "session_id", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "note", type = "STRING", mode = "NULLABLE", description = "" },
      ]
    }
    incidents = {
      description = "Incidents of every window (ml/export.py); the window's Postgres is deleted with the cluster."
      partition   = "detected_at"
      clustering  = ["service"]
      schema = [
        { name = "id", type = "STRING", mode = "REQUIRED", description = "" },
        { name = "service", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "source", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "title", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "severity", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "status", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "detected_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" },
        { name = "resolved_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" },
        { name = "root_cause", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "metadata", type = "JSON", mode = "NULLABLE", description = "" },
        { name = "exported_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" },
      ]
    }
    incident_events = {
      description = "Every incident's timeline (status changes, approvals, actions, detector labels)."
      partition   = "created_at"
      clustering  = ["incident_id"]
      schema = [
        { name = "id", type = "STRING", mode = "REQUIRED", description = "" },
        { name = "incident_id", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "event_type", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "payload", type = "JSON", mode = "NULLABLE", description = "" },
        { name = "created_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" },
      ]
    }
    shadow = {
      description = "The challenger detector's verdicts next to the champion's, one row per service-minute (ml/shadow.py)."
      partition   = "ts"
      clustering  = ["challenger_version"]
      schema = [
        { name = "ts", type = "TIMESTAMP", mode = "REQUIRED", description = "" },
        { name = "service", type = "STRING", mode = "REQUIRED", description = "" },
        { name = "champion_version", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "challenger_version", type = "STRING", mode = "REQUIRED", description = "" },
        { name = "champion_score", type = "FLOAT", mode = "NULLABLE", description = "" },
        { name = "champion_alarm", type = "BOOLEAN", mode = "NULLABLE", description = "" },
        { name = "challenger_score", type = "FLOAT", mode = "NULLABLE", description = "" },
        { name = "challenger_alarm", type = "BOOLEAN", mode = "NULLABLE", description = "" },
        { name = "recorded_at", type = "TIMESTAMP", mode = "NULLABLE", description = "" },
      ]
    }
  }
}

resource "google_bigquery_table" "ml" {
  for_each            = local.tables
  dataset_id          = google_bigquery_dataset.ml.dataset_id
  table_id            = each.key
  description         = each.value.description
  deletion_protection = true
  clustering          = each.value.clustering
  schema              = jsonencode([for c in each.value.schema : { for k, v in c : k => v if v != "" }])

  time_partitioning {
    type  = "DAY"
    field = each.value.partition
  }
}

# Each inject paired with the next recover of the same fault: the labelled fault runs.
resource "google_bigquery_table" "fault_runs" {
  dataset_id          = google_bigquery_dataset.ml.dataset_id
  table_id            = "fault_runs"
  deletion_protection = false
  view {
    use_legacy_sql = false
    query          = <<-SQL
      SELECT
        i.fault_id, i.target, i.category, i.mechanism, i.source, i.session_id,
        i.ts AS started_at,
        (SELECT MIN(r.ts) FROM `${var.project_id}.sentinel_ml.fault_events` r
          WHERE r.event = 'recover' AND r.fault_id = i.fault_id AND r.ts > i.ts) AS ended_at
      FROM `${var.project_id}.sentinel_ml.fault_events` i
      WHERE i.event = 'inject'
    SQL
  }
  depends_on = [google_bigquery_table.ml]
}

# --- Demo logs (Drain3 templates, P4-T2) -------------------------------------------------------------
# The demo's container logs, minus the load generator and the proxy's per-request access lines (most of the
# volume, no signal the Watcher lacks). Logging writes date-partitioned tables named after each log (stdout,
# stderr) into the dataset.

resource "google_logging_project_sink" "demo_logs" {
  name                   = "sentinel-demo-logs"
  destination            = "bigquery.googleapis.com/projects/${var.project_id}/datasets/${google_bigquery_dataset.ml.dataset_id}"
  filter                 = <<-EOT
    resource.type="k8s_container"
    resource.labels.namespace_name="otel-demo"
    -resource.labels.container_name=("load-generator" OR "frontend-proxy" OR "otel-collector" OR "flagd" OR "flagd-ui")
  EOT
  unique_writer_identity = true
  bigquery_options {
    use_partitioned_tables = true
  }
}

resource "google_bigquery_dataset_iam_member" "sink_writer" {
  dataset_id = google_bigquery_dataset.ml.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_logging_project_sink.demo_logs.writer_identity
}

# --- Sentinel writes its exports here (the CronJob and the console's fault records) ---------------------

resource "google_bigquery_dataset_iam_member" "agents" {
  dataset_id = google_bigquery_dataset.ml.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.agents.email}"
}

resource "google_project_iam_member" "agents_bigquery_jobs" {
  project = var.project_id
  role    = "roles/bigquery.jobUser" # load and merge jobs; data access stays limited to the dataset above
  member  = "serviceAccount:${google_service_account.agents.email}"
}

output "ml_dataset" {
  value = "${var.project_id}.${google_bigquery_dataset.ml.dataset_id}"
}

# --- Spark on Dataproc Serverless (P4-T2) and, later, the training pipeline ------------------------------
# One bucket for LogHub, job code, Spark outputs and pipeline artifacts (~1.5 GB, a few cents a month).

resource "google_project_service" "dataproc" {
  service            = "dataproc.googleapis.com"
  disable_on_destroy = false
}

resource "google_storage_bucket" "ml" {
  name                        = "${var.project_id}-ml"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning {
    enabled = false
  }
  lifecycle_rule {
    condition {
      age            = 30
      matches_prefix = ["tmp/", "dataproc-staging/"]
    }
    action {
      type = "Delete"
    }
  }
}

# The identity of Spark batches (and of the pipeline, P4-T6): reads and writes the ML bucket and dataset only.
resource "google_service_account" "ml" {
  account_id   = "sentinel-ml"
  display_name = "Sentinel ML jobs (Dataproc batches, training pipeline)"
}

resource "google_project_iam_member" "ml" {
  for_each = toset([
    "roles/dataproc.worker",          # run as a Dataproc Serverless batch
    "roles/bigquery.jobUser",         # queries and loads
    "roles/bigquery.readSessionUser", # the Spark BigQuery connector reads through the Storage Read API
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.ml.email}"
}

resource "google_bigquery_dataset_iam_member" "ml" {
  dataset_id = google_bigquery_dataset.ml.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.ml.email}"
}

resource "google_storage_bucket_iam_member" "ml" {
  bucket = google_storage_bucket.ml.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.ml.email}"
}

# The owner submits batches as this account.
resource "google_service_account_iam_member" "ml_owner" {
  count              = var.iap_user == "" ? 0 : 1
  service_account_id = google_service_account.ml.name
  role               = "roles/iam.serviceAccountUser"
  member             = "user:${var.iap_user}"
}

# Dataproc Serverless workers talk to each other on any port inside the subnet (a documented requirement).
resource "google_compute_firewall" "subnet_internal" {
  name          = "sentinel-subnet-internal"
  network       = google_compute_network.sentinel.name
  direction     = "INGRESS"
  source_ranges = [google_compute_subnetwork.sentinel.ip_cidr_range]
  allow {
    protocol = "tcp"
  }
  allow {
    protocol = "udp"
  }
  allow {
    protocol = "icmp"
  }
}

output "ml_bucket" {
  value = google_storage_bucket.ml.name
}

output "ml_service_account" {
  value = google_service_account.ml.email
}

# --- Training pipeline (P4-T6): Vertex AI Pipelines, Model Registry, Experiments; the ml image built by Cloud Build.

resource "google_project_service" "ml_pipeline" {
  for_each           = toset(["aiplatform.googleapis.com", "cloudbuild.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}

resource "google_project_iam_member" "ml_pipeline" {
  for_each = toset([
    "roles/aiplatform.user",   # run pipeline steps, register model versions, log experiment runs
    "roles/logging.logWriter", # Cloud Build and pipeline step logs
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.ml.email}"
}

# Cloud Build runs as sentinel-ml (infra/env/build_ml_image.sh) and pushes the ml image.
resource "google_artifact_registry_repository_iam_member" "ml_images" {
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.ml.email}"
}

# Vertex AI pulls the ml image for each pipeline step as its custom-code service agent (created with the API).
resource "google_artifact_registry_repository_iam_member" "vertex_pulls_ml_image" {
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-aiplatform-cc.iam.gserviceaccount.com"
}

# The backend loads the registry's champion (and challenger, P4-T7): read the registry and the artifacts only.
resource "google_project_iam_member" "agents_model_registry" {
  project = var.project_id
  role    = "roles/aiplatform.viewer"
  member  = "serviceAccount:${google_service_account.agents.email}"
}

resource "google_storage_bucket_iam_member" "agents_models" {
  bucket = google_storage_bucket.ml.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.agents.email}"
}

# --- The evaluation's scenario recorder (P5-T1) -----------------------------------------------------------
# Reads metrics and logs, writes recordings to the bucket's eval/ folder and faults to the journal. Used only by
# the recorder's Job in target-only windows (deploy/eval/recorder.yaml); Sentinel never has this identity.

resource "google_service_account" "recorder" {
  account_id   = "sentinel-recorder"
  display_name = "Records evaluation scenarios"
}

resource "google_project_iam_member" "recorder" {
  for_each = toset(["roles/monitoring.viewer", "roles/logging.viewer", "roles/bigquery.jobUser"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.recorder.email}"
}

resource "google_bigquery_dataset_iam_member" "recorder" {
  dataset_id = google_bigquery_dataset.ml.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.recorder.email}"
}

# Listing cannot be limited to a folder, so reading covers the bucket; writing covers eval/ only.
resource "google_storage_bucket_iam_member" "recorder_read" {
  bucket = google_storage_bucket.ml.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.recorder.email}"
}

resource "google_storage_bucket_iam_member" "recorder_write" {
  bucket = google_storage_bucket.ml.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${google_service_account.recorder.email}"
  condition {
    title      = "eval folder only"
    expression = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.ml.name}/objects/eval/\")"
  }
}

# The identity pool exists only while a cluster has been created in the project; the binding itself is free.
resource "google_service_account_iam_member" "recorder_workload_identity" {
  service_account_id = google_service_account.recorder.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[sentinel-eval/recorder]"
}
