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
        { name = "event", type = "STRING", mode = "REQUIRED", description = "inject, recover, session_start or session_end" },
        { name = "fault_id", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "target", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "category", type = "STRING", mode = "NULLABLE", description = "Incident type the fault should produce" },
        { name = "mechanism", type = "STRING", mode = "NULLABLE", description = "" },
        { name = "source", type = "STRING", mode = "NULLABLE", description = "cli, live_eval, console, collector, backfill" },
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
