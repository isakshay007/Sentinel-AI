# SLOs for the target system (OpenTelemetry Demo)

Sentinel's job is to keep these SLOs green. They are the ground truth for detection (the Watcher), for
verification after a fix (the Verifier) and for the evals (phase 5). Sentinel's own SLOs (time to detect,
time to diagnose, API availability) come in phase 6.

**Status:** defined in P2-T2. Created as Cloud Monitoring SLOs with burn-rate alerts in P2-T4, once the
collector exports to Google Cloud. Until then the span metrics stop at the collector.

## Where the SLIs come from

The demo's collector turns every span into metrics with the `span_metrics` connector (default settings):

- `traces.span.metrics.calls` — counter, by `service.name`, `span.name`, `span.kind`, `status.code`
- `traces.span.metrics.duration` — histogram (ms), same dimensions

Only `SPAN_KIND_SERVER` spans count, so each request is counted once, by the service that answered it.
"Bad" means `status.code = STATUS_CODE_ERROR`. Exact span names are confirmed against real metrics in P2-T4.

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

Alerting (P2-T4): multi-window burn rates from the SRE workbook. Page when the 1-hour burn rate exceeds 14.4
and the 5-minute rate confirms; open a ticket when the 6-hour burn rate exceeds 6 and the 30-minute rate
confirms. Sentinel's Watcher reads the same burn rates.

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
