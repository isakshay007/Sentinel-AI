# Window reaper: closes a GKE work window nobody closed (ADR-0003). Every 30 minutes Cloud Scheduler
# publishes a tick; the function deletes a cluster older than var.window_max_hours, then the volume disks, alert
# policies, Ingress load balancer and window address it left behind. Cost: ~$0 (Scheduler's 3 free jobs, Cloud Run and Pub/Sub free tiers).

resource "google_pubsub_topic" "reaper_tick" {
  name = "window-reaper-tick"

  depends_on = [google_project_service.enabled]
}

resource "google_cloud_scheduler_job" "reaper" {
  name      = "window-reaper"
  region    = var.region
  schedule  = "*/30 * * * *"
  time_zone = "Etc/UTC"

  pubsub_target {
    topic_name = google_pubsub_topic.reaper_tick.id
    data       = base64encode("tick")
  }

  depends_on = [google_project_service.enabled]
}

# Least privilege: exactly the calls main.py makes, nothing else on the project.
resource "google_project_iam_custom_role" "reaper" {
  role_id     = "windowReaper"
  title       = "Window reaper"
  description = "Delete a forgotten GKE cluster and what it leaves: volume disks, alert policies, load balancer"
  permissions = [
    "compute.backendServices.delete",
    "compute.backendServices.list",
    "compute.disks.delete",
    "compute.disks.list",
    "compute.globalAddresses.delete",
    "compute.globalAddresses.list",
    "compute.globalForwardingRules.delete",
    "compute.globalForwardingRules.list",
    "compute.healthChecks.delete",
    "compute.healthChecks.list",
    "compute.networkEndpointGroups.delete",
    "compute.networkEndpointGroups.list",
    "compute.sslCertificates.delete",
    "compute.sslCertificates.list",
    "compute.targetHttpProxies.delete",
    "compute.targetHttpProxies.list",
    "compute.targetHttpsProxies.delete",
    "compute.targetHttpsProxies.list",
    "compute.urlMaps.delete",
    "compute.urlMaps.list",
    "container.clusters.delete",
    "container.clusters.get",
    "container.clusters.list",
    "container.operations.get",
    "monitoring.alertPolicies.delete",
    "monitoring.alertPolicies.list",
  ]
}

resource "google_service_account" "reaper" {
  account_id   = "window-reaper"
  display_name = "Window reaper: closes a forgotten GKE window"
}

resource "google_project_iam_member" "reaper" {
  project = var.project_id
  role    = google_project_iam_custom_role.reaper.id
  member  = "serviceAccount:${google_service_account.reaper.email}"
}

data "archive_file" "reaper" {
  type        = "zip"
  source_dir  = "${path.module}/../window_reaper"
  output_path = "${path.module}/.build/window_reaper.zip"
  excludes    = ["__pycache__"]
}

resource "google_storage_bucket_object" "reaper" {
  name   = "window_reaper-${data.archive_file.reaper.output_md5}.zip"
  bucket = google_storage_bucket.guard_source.name
  source = data.archive_file.reaper.output_path
}

resource "google_cloudfunctions2_function" "reaper" {
  name     = "window-reaper"
  location = var.region

  build_config {
    runtime         = "python312"
    entry_point     = "on_tick"
    service_account = google_service_account.guard_build.id
    source {
      storage_source {
        bucket = google_storage_bucket.guard_source.name
        object = google_storage_bucket_object.reaper.name
      }
    }
  }

  service_config {
    max_instance_count    = 1
    available_memory      = "256M"
    timeout_seconds       = 120
    ingress_settings      = "ALLOW_INTERNAL_ONLY"
    service_account_email = google_service_account.reaper.email
    environment_variables = {
      PROJECT_ID = var.project_id
      MAX_HOURS  = tostring(var.window_max_hours)
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.reaper_tick.id
    retry_policy          = "RETRY_POLICY_DO_NOT_RETRY" # the next tick is 30 minutes away anyway
    service_account_email = google_service_account.guard_trigger.email
  }

  depends_on = [
    google_project_iam_member.guard_build,
    google_project_iam_member.guard_trigger_receiver,
  ]
}

resource "google_cloud_run_service_iam_member" "reaper_invoker" {
  location = google_cloudfunctions2_function.reaper.location
  service  = google_cloudfunctions2_function.reaper.service_config[0].service
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.guard_trigger.email}"
}
