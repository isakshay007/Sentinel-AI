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
| `stdout`, `stderr`, `otel_demo` | demo log line (container output; the collector's application logs) | Cloud Logging sink `sentinel-demo-logs` | — |
| `log_templates` | Drain3 template (`source` = `demo` or `hdfs`) | the Spark job (`ml/spark/log_features.py`, P4-T2) | `source`, `template_id` |
| `log_minutes` | service, minute, severity and template: line count | same | — |
| `hdfs_blocks` | LogHub HDFS block: event sequence and label | same | `block_id` |
| `shadow` | service and minute the challenger was scored on beside the champion | the backend (`ml/shadow.py`, P4-T7) | `ts`, `service`, `challenger_version` |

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
- from a fault's inject until 5 minutes after its recover (the 5-minute rate windows still hold the fault), on
  the faulted service: the fault's `category`;
- in that span, on every other service: `other_fault` (a cascade is real, so these minutes are neither normal
  nor the fault's type; detectors are not scored on them);
- otherwise: normal, except in a session's first 10 minutes (left unlabelled): a session can start right after the
  demo was deployed, and the first real data showed its cold start (errors and slow requests on `checkout` and
  `frontend` for ~6 minutes).

A **disruption** nobody injected is recorded after the fact (`python -m faults disruption --start --end --note`,
events `disruption_start` and `disruption_end`). Its minutes, plus 5 minutes of lag, are left unlabelled. A
fault run it cut short (the disruption began before the recover) is dropped and all its minutes are unlabelled:
its label would describe a fault that never ran its course. The first one: on 2026-12-23 the cluster's Spot node was preempted at 23:44 UTC (pods down from
~23:43, Ready again at 23:47:36), in the middle of a live-eval `frontend-cpu` run. The metrics barely showed
it: the collector went down with the node and Prometheus carried the last values forward.

Minutes are split by a hash of their 30-minute block (so neighbouring minutes stay together): one block in five
is **test**, one in five **calibration**, the rest **train**. Models learn on train, detector thresholds are set
on calibration, and false alarms are counted on test. The incident-type classifier is cross-validated by fault
run instead (`GroupKFold`), so no run is in both its training and its test fold.

Minutes outside every session are unlabelled and not used for training: someone may have injected a fault by
hand without recording it. The sessions come from:
- `ml.collect` (`source = collector`): the data window's scheduler, Sentinel's Watcher off, so a fault runs its
  full time. The training set.
- `evaluation.live_eval` (`source = live_eval`, note `remediation on`): Sentinel fixes the fault during the
  run, so symptoms can end before the recover. Used to test.
- `ml.backfill` (`source = backfill`): the December 2026 eval runs, rebuilt from `evaluation/results/`.
- `evaluation.recorder` (`source = eval`, P5-T1) journals its faults outside any session on purpose: the evaluation's
  scenarios must never train a model.
- the console and `python -m faults inject|recover` record fault runs too (outside a session unless one is open).

The categories (`faults/catalog.py`) are the incident types the classifier predicts: `service_down`,
`latency_spike`, `cpu_overload`, `memory_leak`, `error_rate_spike`, `bad_deployment`.

## Logs
The demo namespace's container logs, without the load generator, the proxy's access lines, the collector and
flagd (most of the volume, no signal the Watcher lacks). Logging writes day-partitioned `stdout` and `stderr`
tables, and `otel_demo` for the logs the collector forwards. The Spark job (P4-T2) drops init containers and the
collector's own lines, mines Drain3 templates per partition, merges them on the driver and matches every line
against the merged set; `log_minutes` counts lines per service, minute, severity and template.

LogHub's HDFS v1 (11.2 M lines, 575,061 blocks with normal or anomaly labels; Zenodo record 8196385) is the log
parser's benchmark: on its 2k labelled sample Drain3 with these masks groups every line correctly (14 templates).
The full file is in `gs://<project>-ml/loghub/HDFS_v1/`.

The first Dataproc batch (2026-12-24, 7 minutes): HDFS's 11.18 M lines into 46 templates and all 575,061 blocks
(16,838 anomalous, as LogHub publishes); the demo's 286,457 lines into 356 templates and 39,834 `log_minutes`
rows.

## Backfill (2026-12-23)
- `fault_events`: 17 sessions, 38 fault runs from the December eval results (13 service_down, 11 bad_deployment,
  6 cpu_overload, 5 memory_leak, 3 latency_spike); recover times of 7 detection timeouts estimated.
- `metrics`: 10,698 rows (13 services, 2026-12-21 01:31 → 2026-12-22 19:52 UTC, ~13.7 cluster hours).
  `up` is missing for part of 2026-12-21 (the deployment metric was added that day).

## Data window (2026-12-23)
- `ml.collect`: 22 fault runs (every catalog fault, Watcher off), then a 90-minute normal-only session.
- `evaluation.live_eval` with the ML champion: 12 runs, 11 kept (one cut short by the Spot preemption above).
- `metrics`: 8,008 more rows (16:00 → 02:05 UTC). In all: 71 fault runs, 1,599 normal minutes, 70 incidents.

## Commands
```bash
uv run --group ml python -m ml.dataset                 # metrics, journal and incidents → data/cache/dataset.json
ml/spark/submit.sh                                     # the Spark job on Dataproc Serverless (both sources)
uv run python -m ml.export metrics --start 2026-12-22T18:00Z --end 2026-12-22T20:00Z
uv run python -m ml.export all --minutes 30           # needs DATABASE_URL for incidents
uv run python -m ml.collect --context <kube context> --dry-run
uv run python -m ml.backfill --dry-run
uv run python -m faults sync                           # upload the local fault journal (data/fault_events.jsonl)
```
