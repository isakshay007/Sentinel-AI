# SLOs for the target system (OpenTelemetry Demo)

Sentinel's job is to keep these SLOs green. They are the ground truth for detection (the Watcher), for
verification after a fix (the Verifier) and for the evals (phase 5). Sentinel's own SLOs are at the end.

**Status:** defined in P2-T2; live in Cloud Monitoring since P2-T4 (`infra/env/observability.tf`), created by
`infra/env/up.sh` with the cluster and removed by `down.sh`. On kind the span metrics stop at the collector.

## Where the SLIs come from

The demo's collector turns every span into metrics with the `span_metrics` connector (default settings):

- `traces.span.metrics.calls` — counter, by `service.name`, `span.name`, `span.kind`, `status.code`
- `traces.span.metrics.duration` — histogram (ms), same dimensions

Only `SPAN_KIND_SERVER` spans count, so each request is counted once, by the service that answered it.
"Bad" means `status.code = STATUS_CODE_ERROR`. Histogram buckets: 5, 10, 25, 50, 100, 250, 500 ms, 1, 2.5, 5,
10 s (500 ms is the S2 threshold).

In Managed Prometheus (confirmed against real metrics in P2-T4) the metrics are
`traces_span_metrics_calls_total` and `traces_span_metrics_duration_milliseconds`, with labels
`job` = `opentelemetry-demo/<service>`, `span_name`, `span_kind`, `status_code`. The SLO operations are
`oteldemo.CheckoutService/PlaceOrder` (checkout) and `oteldemo.PaymentService/Charge` (payment).
Query them with PromQL, for example the cart's error ratio:

```promql
sum(rate(traces_span_metrics_calls_total{job="opentelemetry-demo/cart", span_kind="SPAN_KIND_SERVER", status_code="STATUS_CODE_ERROR"}[5m]))
  / sum(rate(traces_span_metrics_calls_total{job="opentelemetry-demo/cart", span_kind="SPAN_KIND_SERVER"}[5m]))
```

## SLOs

Window: rolling 1 day. The cluster runs in short windows (ADR-0003), so a 28-day window would never fill.
Production would use 28 days with the same targets.

| # | Journey | SLI (good / valid) | Target | Error budget per day |
| --- | --- | --- | --- | --- |
| S1 | Shop is up | `frontend-proxy` server spans not in error / all `frontend-proxy` server spans | 99.5% | 0.5% of requests |
| S2 | Shop is fast | `frontend-proxy` server spans under 500 ms / all `frontend-proxy` server spans | 95% | 5% of requests |
| S3 | Checkout works | `checkout` `PlaceOrder` spans not in error / all `PlaceOrder` spans | 99% | 1% of orders |
| S4 | Payment works | `payment` `Charge` spans not in error / all `Charge` spans | 99.5% | 0.5% of charges |
| S5 | Cart works | `cart` server spans not in error / all `cart` server spans | 99.5% | 0.5% of cart calls |

Alerting: multi-window burn rates from the SRE workbook, one alert policy each per SLO. Page when the 1-hour
burn rate exceeds 14.4 and the 5-minute rate confirms; ticket when the 6-hour burn rate exceeds 6 and the
30-minute rate confirms. Alerts email the project owner during a window. Sentinel's Watcher reads the same
burn rates (P2-T5): `select_slo_burn_rate("<slo>", "3600s")` through the Monitoring API.

## Which faults hit which SLO

The demo's flagd flags (`deploy/otel-demo`, ConfigMap `flagd-config`) are one fault source; Chaos Mesh and a
bad deploy add the rest. The full catalog is `faults/catalog.py`, measured in `docs/v2/reports/faults-*.md`.

| Flag | Expected SLO impact |
| --- | --- |
| `paymentFailure` (10–100%), `paymentUnreachable` | S4, S3 |
| `cartFailure` (10–100%), `failedReadinessProbe`, `valkeyMemoryPressure` | S5, S1 |
| `productCatalogFailure`, `productCatalogLockContention` | S1, S2 |
| `adHighCpu`, `adManualGc`, `adFailure` | S2 (ads are best-effort; S1 should hold) |
| `recommendationCacheFailure` | S2, then memory growth |
| `emailMemoryLeak` | S3 once email is OOM-killed |
| `intlShippingSlowdown` | S2, S3 latency |
| `loadGeneratorFloodHomepage` | S1, S2 under load |
| `imageSlowLoad`, `webInteractionSlowdown` | Browser-side only; no server SLO (browser traffic is off) |
| Kafka and AI-agent flags | Not applicable: those components are off (`deploy/otel-demo/values.yaml`) |

## Sentinel's own SLOs (P6-T2)

Counted by the backend (`backend/slo.py`), sent over OTLP once a minute, created by `up.sh` once the backend runs.

| # | Objective | SLI (good / valid) | Target |
| --- | --- | --- | --- |
| S6 | Notices in time | incidents opened within 180 s of the first minute the detector calls bad / all incidents | 95% |
| S7 | Diagnoses in time | first diagnoses within 180 s of the incident, the two minutes of watching included / all | 95% |
| S8 | API answers | requests without a server error, Kubernetes' probes left out / all | 99.5% |

"95% within 180 s" is the same as "p95 is at most 180 s". The real distributions are `sentinel_detection_seconds` and
`sentinel_diagnosis_seconds`:

```promql
histogram_quantile(0.95, sum by (le) (rate(sentinel_detection_seconds_bucket[1d])))
```

Alerts: S8 pages when the 1-hour burn rate exceeds 14.4 and the 5-minute rate confirms. S6 and S7 have a few events a day,
too few for that: a ticket when an hour burns faster than 6. None of the three notices a Watcher that has stopped, so one
more alert does: no complete poll for five minutes. Another says that the model provider refuses: three or more
calls in ten minutes and none answered, while the rules go on diagnosing.

What S6 cannot see is the time between a fault and the first minute it shows in a metric. The evaluation measures that
([docs/evals/metrics.md](../evals/metrics.md)).
