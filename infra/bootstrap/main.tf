# Bootstrap layer: always on, costs ~$0/month. Holds the Terraform state bucket and the cost guard:
# a $50 budget with alert emails, and a function that unlinks billing at the cut-off (ADR-0003).

data "google_project" "this" {}

locals {
  budget_name = "${var.project_id} credit"
  services = [
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "eventarc.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "serviceusage.googleapis.com",
    "storage.googleapis.com",
  ]
}

resource "google_project_service" "enabled" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

# --- Terraform state ---------------------------------------------------------------------------

# The bucket is made with gcloud before the first `terraform init` (it has to exist to hold the state);
# this adopts it so its settings are managed here.
import {
  to = google_storage_bucket.tfstate
  id = "${var.project_id}-tfstate"
}

resource "google_storage_bucket" "tfstate" {
  name                        = "${var.project_id}-tfstate"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 10
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled]
}

# --- Budget -> Pub/Sub -------------------------------------------------------------------------

resource "google_pubsub_topic" "budget" {
  name       = "budget-alerts"
  depends_on = [google_project_service.enabled]
}

# The budget API checks that whoever attaches the topic may manage its IAM policy.
resource "google_pubsub_topic_iam_member" "billing_admin" {
  topic  = google_pubsub_topic.budget.id
  role   = "roles/pubsub.admin"
  member = "user:${var.billing_admin}"
}

# Lets the billing admin's token use this project as its API quota project.
resource "google_project_iam_member" "billing_admin_quota" {
  project = var.project_id
  role    = "roles/serviceusage.serviceUsageConsumer"
  member  = "user:${var.billing_admin}"
}

resource "google_billing_budget" "credit" {
  provider        = google.billing
  billing_account = var.billing_account
  display_name    = local.budget_name

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
    # Count spend *before* the education credit (a PROMOTION credit) so the budget tracks how much of
    # the credit is used. Free tier and sustained-use discounts are real savings, so they are subtracted.
    credit_types_treatment = "INCLUDE_SPECIFIED_CREDITS"
    credit_types           = ["FREE_TIER", "SUSTAINED_USAGE_DISCOUNT"]
    custom_period {
      start_date {
        year  = 2026
        month = 12
        day   = 1
      }
      end_date {
        year  = 2027
        month = 10
        day   = 1
      }
    }
  }

  amount {
    specified_amount {
      currency_code = "USD"
      units         = tostring(var.budget_usd)
    }
  }

  dynamic "threshold_rules" {
    for_each = var.alert_thresholds
    content {
      threshold_percent = threshold_rules.value
      spend_basis       = "CURRENT_SPEND"
    }
  }

  all_updates_rule {
    pubsub_topic                    = google_pubsub_topic.budget.id
    schema_version                  = "1.0"
    disable_default_iam_recipients  = false # billing admins still get the alert emails
    enable_project_level_recipients = true  # project owners get them too
  }

  depends_on = [
    google_pubsub_topic_iam_member.billing_admin,
    google_project_iam_member.billing_admin_quota,
  ]
}

# --- Guard function ----------------------------------------------------------------------------

resource "google_service_account" "guard" {
  account_id   = "budget-guard"
  display_name = "Budget guard: unlinks billing at the cut-off"
}

# The function's only roles: link/unlink billing on this project, and read the project
# (getBillingInfo needs resourcemanager.projects.get, which billing.projectManager lacks).
resource "google_project_iam_member" "guard_billing" {
  for_each = toset(["roles/billing.projectManager", "roles/browser"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.guard.email}"
}

resource "google_service_account" "guard_build" {
  account_id   = "budget-guard-build"
  display_name = "Builds the budget guard function"
}

resource "google_project_iam_member" "guard_build" {
  for_each = toset(["roles/cloudbuild.builds.builder", "roles/logging.logWriter"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.guard_build.email}"
}

resource "google_service_account" "guard_trigger" {
  account_id   = "budget-guard-trigger"
  display_name = "Delivers budget notifications to the guard"
}

resource "google_project_iam_member" "guard_trigger_receiver" {
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.guard_trigger.email}"
}

resource "google_storage_bucket" "guard_source" {
  name                        = "${var.project_id}-guard-source"
  location                    = upper(var.region)
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true

  depends_on = [google_project_service.enabled]
}

data "archive_file" "guard" {
  type        = "zip"
  source_dir  = "${path.module}/../budget_guard"
  output_path = "${path.module}/.build/budget_guard.zip"
  excludes    = ["__pycache__"]
}

resource "google_storage_bucket_object" "guard" {
  name   = "budget_guard-${data.archive_file.guard.output_md5}.zip"
  bucket = google_storage_bucket.guard_source.name
  source = data.archive_file.guard.output_path
}

resource "google_cloudfunctions2_function" "guard" {
  name     = "budget-guard"
  location = var.region

  build_config {
    runtime         = "python312"
    entry_point     = "on_budget"
    service_account = google_service_account.guard_build.id
    source {
      storage_source {
        bucket = google_storage_bucket.guard_source.name
        object = google_storage_bucket_object.guard.name
      }
    }
  }

  service_config {
    max_instance_count    = 1
    available_memory      = "256M"
    timeout_seconds       = 60
    ingress_settings      = "ALLOW_INTERNAL_ONLY"
    service_account_email = google_service_account.guard.email
    environment_variables = {
      PROJECT_ID  = var.project_id
      BUDGET_NAME = local.budget_name
      CUT_OFF_USD = tostring(var.cut_off_usd)
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.budget.id
    retry_policy          = "RETRY_POLICY_RETRY"
    service_account_email = google_service_account.guard_trigger.email
  }

  depends_on = [
    google_project_iam_member.guard_build,
    google_project_iam_member.guard_trigger_receiver,
  ]
}

resource "google_cloud_run_service_iam_member" "guard_invoker" {
  location = google_cloudfunctions2_function.guard.location
  service  = google_cloudfunctions2_function.guard.service_config[0].service
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.guard_trigger.email}"
}
