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

resource "google_monitoring_notification_channel" "email" {
  count        = local.slo_enabled && var.alert_email != "" ? 1 : 0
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
