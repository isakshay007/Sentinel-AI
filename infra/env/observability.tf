# Telemetry and SLOs (P2-T4, docs/v2/slo.md). Everything here exists only while the cluster does: alert
# conditions cost $0.10 a month each, and SLOs without a cluster would only report "no data".
# SLOs need var.slos too: Cloud Monitoring refuses an SLO until the metric it reads exists, so up.sh applies
# them in a second step, once the demo has been exporting for a minute or two.

data "google_project" "this" {}

locals {
  slo_enabled = var.cluster && var.slos

  # The demo's collector writes as its Kubernetes service account through Workload Identity: no Google
  # service account and no key.
  collector_principal = join("/", [
    "principal://iam.googleapis.com/projects/${data.google_project.this.number}/locations/global",
    "workloadIdentityPools/${var.project_id}.svc.id.goog/subject/ns/otel-demo/sa/otel-collector",
  ])

  # Span metrics after Managed Prometheus's translation (traces.span.metrics.calls → ..._calls_total).
  calls    = "metric.type=\"prometheus.googleapis.com/traces_span_metrics_calls_total/counter\" resource.type=\"prometheus_target\""
  duration = "metric.type=\"prometheus.googleapis.com/traces_span_metrics_duration_milliseconds/histogram\" resource.type=\"prometheus_target\""
  error    = "metric.label.status_code=\"STATUS_CODE_ERROR\""

  # One entry per SLO in docs/v2/slo.md. `match` selects the valid requests: the service that answers
  # (job = service.namespace/service.name) and its server spans, optionally one operation.
  slos = {
    s1-shop-up = {
      name  = "S1 Shop is up"
      goal  = 0.995
      match = "resource.label.job=\"opentelemetry-demo/frontend-proxy\" metric.label.span_kind=\"SPAN_KIND_SERVER\""
    }
    s2-shop-fast = {
      name       = "S2 Shop is fast (under 500 ms)"
      goal       = 0.95
      match      = "resource.label.job=\"opentelemetry-demo/frontend-proxy\" metric.label.span_kind=\"SPAN_KIND_SERVER\""
      latency_ms = 500
    }
    s3-checkout = {
      name  = "S3 Checkout works"
      goal  = 0.99
      match = "resource.label.job=\"opentelemetry-demo/checkout\" metric.label.span_name=\"oteldemo.CheckoutService/PlaceOrder\""
    }
    s4-payment = {
      name  = "S4 Payment works"
      goal  = 0.995
      match = "resource.label.job=\"opentelemetry-demo/payment\" metric.label.span_name=\"oteldemo.PaymentService/Charge\""
    }
    s5-cart = {
      name  = "S5 Cart works"
      goal  = 0.995
      match = "resource.label.job=\"opentelemetry-demo/cart\" metric.label.span_kind=\"SPAN_KIND_SERVER\""
    }
  }

  # Sentinel's own (backend/slo.py): each a counter with a yes/no label, sent over OTLP. Names stay as written there.
  sentinel_slos = {
    s6-detects-in-time = {
      name   = "S6 Sentinel notices in time (180 s)"
      goal   = 0.95
      metric = "sentinel_detections"
      good   = "in_time"
    }
    s7-diagnoses-in-time = {
      name   = "S7 Sentinel diagnoses in time (180 s)"
      goal   = 0.95
      metric = "sentinel_diagnoses"
      good   = "in_time"
    }
    s8-api-answers = {
      name   = "S8 Sentinel's API answers"
      goal   = 0.995
      metric = "sentinel_http_requests"
      good   = "ok"
    }
  }
  sentinel_slo_enabled = var.cluster && var.sentinel_slos

  # Multi-window burn-rate alerts from the SRE workbook: a long window that proves the budget is burning
  # and a short one that proves it still is.
  burn_alerts = {
    page   = { long = "3600s", short = "300s", rate = 14.4, severity = "CRITICAL" }
    ticket = { long = "21600s", short = "1800s", rate = 6, severity = "WARNING" }
  }
  slo_alerts = {
    for pair in setproduct(keys(local.slos), keys(local.burn_alerts)) : "${pair[0]}-${pair[1]}" => {
      slo   = pair[0]
      alert = pair[1]
    }
  }
}

resource "google_project_iam_member" "collector" {
  for_each = var.cluster ? toset([
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ]) : toset([])
  project = var.project_id
  role    = each.value
  member  = local.collector_principal

  depends_on = [google_container_cluster.sentinel] # the Workload Identity pool comes with the cluster
}

resource "google_monitoring_custom_service" "demo" {
  count        = local.slo_enabled ? 1 : 0
  service_id   = "otel-demo"
  display_name = "OpenTelemetry Demo shop"

  depends_on = [google_project_service.enabled]
}

resource "google_monitoring_slo" "slo" {
  for_each            = local.slo_enabled ? local.slos : {}
  service             = google_monitoring_custom_service.demo[0].service_id
  slo_id              = each.key
  display_name        = each.value.name
  goal                = each.value.goal
  rolling_period_days = 1 # windows are short (ADR-0003); production would use 28

  request_based_sli {
    dynamic "good_total_ratio" {
      for_each = lookup(each.value, "latency_ms", null) == null ? [1] : []
      content {
        total_service_filter = "${local.calls} ${each.value.match}"
        bad_service_filter   = "${local.calls} ${each.value.match} ${local.error}"
      }
    }
    dynamic "distribution_cut" {
      for_each = lookup(each.value, "latency_ms", null) == null ? [] : [1]
      content {
        distribution_filter = "${local.duration} ${each.value.match}"
        range {
          max = each.value.latency_ms
        }
      }
    }
  }
}

resource "google_monitoring_custom_service" "sentinel" {
  count        = local.sentinel_slo_enabled ? 1 : 0
  service_id   = "sentinel"
  display_name = "Sentinel"

  depends_on = [google_project_service.enabled]
}

resource "google_monitoring_slo" "sentinel" {
  for_each            = local.sentinel_slo_enabled ? local.sentinel_slos : {}
  service             = google_monitoring_custom_service.sentinel[0].service_id
  slo_id              = each.key
  display_name        = each.value.name
  goal                = each.value.goal
  rolling_period_days = 1

  request_based_sli {
    good_total_ratio {
      total_service_filter = "metric.type=\"prometheus.googleapis.com/${each.value.metric}/counter\" resource.type=\"prometheus_target\""
      bad_service_filter   = "metric.type=\"prometheus.googleapis.com/${each.value.metric}/counter\" resource.type=\"prometheus_target\" metric.label.${each.value.good}=\"false\""
    }
  }
}

# A few incidents a day are too few for burn windows of minutes: only the API has enough events to page on. The other
# two open a ticket when an hour's events burn the budget. That they are silent proves nothing, so the last policy
# watches the Watcher: no complete poll for five minutes means nobody is looking.
resource "google_monitoring_alert_policy" "sentinel_burn" {
  for_each     = local.sentinel_slo_enabled ? local.sentinel_slos : {}
  display_name = "${each.value.name}: burning"
  combiner     = "AND"
  severity     = each.key == "s8-api-answers" ? "CRITICAL" : "WARNING"
  user_labels  = { window = "true" }

  dynamic "conditions" {
    for_each = each.key == "s8-api-answers" ? { long = "3600s", short = "300s" } : { long = "3600s" }
    content {
      display_name = "${conditions.key} window burn rate"
      condition_threshold {
        filter          = format("select_slo_burn_rate(\"%s\", \"%s\")", google_monitoring_slo.sentinel[each.key].name, conditions.value)
        comparison      = "COMPARISON_GT"
        threshold_value = each.key == "s8-api-answers" ? 14.4 : 6
        duration        = "0s"
      }
    }
  }

  notification_channels = google_monitoring_notification_channel.email[*].id
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    mime_type = "text/markdown"
    content   = "Sentinel's own SLO `${each.key}` is burning its error budget. See docs/v2/slo.md."
  }
}

resource "google_monitoring_alert_policy" "sentinel_blind" {
  count        = local.sentinel_slo_enabled ? 1 : 0
  display_name = "Sentinel is not looking: no complete poll for 5 minutes"
  combiner     = "OR"
  severity     = "CRITICAL"
  user_labels  = { window = "true" }

  conditions {
    display_name = "no complete poll"
    condition_prometheus_query_language {
      query    = "(sum(increase(sentinel_polls{complete=\"true\"}[5m])) or vector(0)) < 1"
      duration = "60s"
    }
  }

  notification_channels = google_monitoring_notification_channel.email[*].id
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    mime_type = "text/markdown"
    content   = "The Watcher is down or cannot read telemetry. Look at the backend's pod and at Managed Prometheus. See docs/v2/slo.md."
  }
}

# Without the model the rules diagnose, and nothing else says so (docs/postmortems/2026-12-27-model-provider-refuses.md).
resource "google_monitoring_alert_policy" "sentinel_no_model" {
  count        = local.sentinel_slo_enabled ? 1 : 0
  display_name = "Sentinel works without its model: every call refused for 10 minutes"
  combiner     = "OR"
  severity     = "WARNING"
  user_labels  = { window = "true" }

  conditions {
    display_name = "three or more refused, none answered"
    condition_prometheus_query_language {
      query    = "sum(increase(sentinel_model_calls{answered=\"false\"}[10m])) >= 3 and (sum(increase(sentinel_model_calls{answered=\"true\"}[10m])) or vector(0)) < 1"
      duration = "0s"
    }
  }

  notification_channels = google_monitoring_notification_channel.email[*].id
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    mime_type = "text/markdown"
    content   = "Incidents are diagnosed by rules only. Check the right roles/aiplatform.user of sentinel-agents, the quota, and Vertex AI's status. See docs/v2/slo.md."
  }
}

resource "google_monitoring_notification_channel" "email" {
  count        = (local.slo_enabled || local.sentinel_slo_enabled) && var.alert_email != "" ? 1 : 0
  display_name = "SLO alerts"
  type         = "email"
  labels       = { email_address = var.alert_email }

  depends_on = [google_project_service.enabled]
}

resource "google_monitoring_alert_policy" "burn" {
  for_each     = local.slo_enabled ? local.slo_alerts : {}
  display_name = "${local.slos[each.value.slo].name}: ${each.value.alert} (burn rate > ${local.burn_alerts[each.value.alert].rate})"
  combiner     = "AND"
  severity     = local.burn_alerts[each.value.alert].severity
  user_labels  = { window = "true" } # the window reaper deletes these if a cluster is deleted without down.sh

  dynamic "conditions" {
    for_each = ["long", "short"]
    content {
      display_name = "${conditions.value} window burn rate"
      condition_threshold {
        filter = format(
          "select_slo_burn_rate(\"%s\", \"%s\")",
          google_monitoring_slo.slo[each.value.slo].name,
          local.burn_alerts[each.value.alert][conditions.value],
        )
        comparison      = "COMPARISON_GT"
        threshold_value = local.burn_alerts[each.value.alert].rate
        duration        = "0s"
      }
    }
  }

  notification_channels = google_monitoring_notification_channel.email[*].id
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    mime_type = "text/markdown"
    content   = "SLO `${each.value.slo}` is burning its error budget. See docs/v2/slo.md; faults that hit it are in faults/catalog.py."
  }
}
