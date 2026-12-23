# Sentinel's training data (BigQuery `sentinel_ml`)

Phase 4's models learn from one BigQuery dataset in `us-central1` (`infra/env/ml.tf`). It outlives every GKE
window; storage stays inside BigQuery's 10 GB free tier, writes are load jobs (free), and reads scan megabytes.

| Table | One row per | Written by | Key |
| --- | --- | --- | --- |
| `metrics` | service and minute | `python -m ml.export metrics` (CronJob every 15 min in a window; backfill any time) | `ts`, `service` |
| `fault_events` | inject, recover, session start or end | the fault journal (`faults/journal.py`) | `ts`, `event` |
| `fault_runs` (view) | fault run: each inject with the next recover of the same fault | — | — |
| `incidents` | incident, in its latest state | `python -m ml.export incidents` (CronJob, and `down.sh` before the cluster goes) | `id` |
| `incident_events` | timeline event (status, approvals, actions, `detector_label`) | same | `id` |
| `stdout`, `stderr` | demo container log line | Cloud Logging sink `sentinel-demo-logs` | — |

## metrics
The Watcher's own PromQL (`backend.telemetry.batch_queries`) as range queries at a 60 s step: `up` (available
replicas), `cpu_percent` (of the CPU limit; null for containers without one, which is most of them),
`memory_percent` (of the limit, else the request), `response_time_ms` (p95 of server spans, 5 min),
`error_rate` (server spans, 5 min), `restarts` (container restarts in the last 5 min). A model therefore trains
on exactly what the Watcher sees at a poll.

Managed Prometheus keeps GKE system metrics (CPU, memory, restarts) for **6 weeks** and the demo's span metrics
for 24 months, so metrics can be exported after a window closes, but not much later.

## Labels: sessions and fault runs
A minute is labelled only inside a **session** (`session_start` … `session_end` in `fault_events`):
- inside a fault run (inject to recover) of a fault on that service: the fault's `category`;
- otherwise: normal.

Minutes outside every session are unlabelled and not used for training: someone may have injected a fault by
hand without recording it. The sessions come from:
- `ml.collect` (`source = collector`): the data window's scheduler, Sentinel's Watcher off, so a fault runs its
  full time. The training set.
- `evaluation.live_eval` (`source = live_eval`, note `remediation on`): Sentinel fixes the fault during the
  run, so symptoms can end before the recover. Used to test.
- `ml.backfill` (`source = backfill`): the December 2026 eval runs, rebuilt from `evaluation/results/`.
- the console and `python -m faults inject|recover` record fault runs too (outside a session unless one is open).

The categories (`faults/catalog.py`) are the incident types the classifier predicts: `service_down`,
`latency_spike`, `cpu_overload`, `memory_leak`, `error_rate_spike`, `bad_deployment`.

## Logs
The demo namespace's container logs, without the load generator, the proxy's access lines, the collector and
flagd (most of the volume, no signal the Watcher lacks). Logging writes day-partitioned `stdout` and `stderr`
tables. Drain3 turns them into templates (P4-T2).

## Backfill (2026-12-23)
- `fault_events`: 17 sessions, 38 fault runs from the December eval results (13 service_down, 11 bad_deployment,
  6 cpu_overload, 5 memory_leak, 3 latency_spike); recover times of 7 detection timeouts estimated.
- `metrics`: 10,698 rows (13 services, 2026-12-21 01:31 → 2026-12-22 19:52 UTC, ~13.7 cluster hours).
  `up` is missing for part of 2026-12-21 (the deployment metric was added that day).

## Commands
```bash
uv run python -m ml.export metrics --start 2026-12-22T18:00Z --end 2026-12-22T20:00Z
uv run python -m ml.export all --minutes 30           # needs DATABASE_URL for incidents
uv run python -m ml.collect --context <kube context> --dry-run
uv run python -m ml.backfill --dry-run
uv run python -m faults sync                           # upload the local fault journal (data/fault_events.jsonl)
```
