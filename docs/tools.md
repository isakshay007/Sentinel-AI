# SentinelAI — MCP Tools Reference

## Overview

SentinelAI uses 4 MCP servers exposing 19 tools that agents call over the Model Context Protocol. Each server runs
as a stdio subprocess of the backend (ADR-0002).

```
┌─────────────────────────────────────────────────────────────────────┐
│                    Incident Commander's agents                      │
│              route every call through agents/tools.py               │
└──────────┬───────────────────┬──────────────┬──────────────┬────────┘
           │                   │              │              │
           ▼                   ▼              ▼              ▼
   ┌──────────────┐    ┌──────────────┐ ┌──────────┐  ┌───────────┐
   │ TelemetryMCP │    │KubernetesMCP │ │ AlertMCP │  │ GitOpsMCP │
   │   6 tools    │    │   8 tools    │ │ 3 tools  │  │  1 tool   │
   └──────────────┘    └──────────────┘ └──────────┘  └───────────┘
   Managed Prometheus,  Kubernetes API   simulated     GitHub REST
   Cloud Logging,       (sentinel SA)                  (rollback PRs)
   traces' service graph
```

`agents/tools.py` is the single table of tool → server and tool → risk tier. Every `service` argument must be a
Kubernetes name (`[a-z0-9-]`, at most 63 characters) before it reaches PromQL, a log filter or the API.

---

## TelemetryMCP Server (mcp_servers/telemetry_server.py)

Everything the agents read about the demo's behaviour, read-only, from Google Cloud (`backend/telemetry.py`,
ADR-0005). Metrics are PromQL on Managed Service for Prometheus: error rate and p95 latency from the collector's
span metrics (server spans), CPU and memory from GKE's container metrics as a percentage of the container's limit
(or request when it has none), restarts and availability from cluster metrics. Logs are Cloud Logging entries
from the service's containers (`resource.type="k8s_container"`); GKE marks stderr ERROR and stdout INFO unless the
line is JSON with its own severity. The service graph is the collector's `servicegraph` connector
(`traces_service_graph_request_total{client, server}`).

| Tool | Risk | Description |
|------|------|-------------|
| `get_current_metrics` | safe | Latest CPU %, memory %, p95 latency, error rate, restarts, up, health status |
| `get_metric_history` | safe | A metric over time with trend and statistics |
| `detect_anomaly` | safe | Whether one metric is part of an anomaly now, by the champion ML detector |
| `classify_incident` | safe | What kind of fault a service's last minutes look like (LightGBM prior with SHAP), and the expected time to recover |
| `search_logs` | safe | A service's logs by keyword, minimum severity and time range |
| `get_recent_errors` | safe | Recent ERROR (and by default WARNING) entries, counted by level |
| `get_service_graph` | safe | Who calls whom: from traces, else the demo's known architecture |

### get_current_metrics
```
Args:    service: str, window_minutes: int = 5 (1-15; rates, latency and restarts over that window)
Returns: { service, health_status, up, metrics: { cpu_percent, memory_percent, response_time_ms, error_rate,
           restarts }, thresholds: {...} }
The Verifier asks for a short window that starts after its fix, so the fault's minutes do not count against it.
```

### get_metric_history
```
Args:    service: str, metric: cpu_percent | memory_percent | response_time_ms | error_rate | restarts,
         minutes: int = 60
Returns: { data_points, trend, values: [[timestamp, value]...], min, max, avg, statistics: {...} }
```

### detect_anomaly
```
Args:    service: str, metric: str
Returns: { is_anomalous, severity: "normal"|"warning"|"critical",
           evidence: { current_value, threshold, detector, score, detector_threshold } }
```
The champion detector (docs/ml/models.md) scores the service's last minutes; the metric is anomalous when that
score is over the detector's threshold and the metric itself moved past `threshold` (its normal plus 3 spreads).
Critical at 1.5× the detector's threshold, or for a restart. No telemetry, or telemetry that cannot be read,
counts as a critical anomaly.

### classify_incident
```
Args:    service: str
Returns: { available, probabilities: { <type>: p }, top, explanation: [{feature, shap}], model, version,
           trained_on_runs, recovery: { seconds, explanation, mae_seconds } }
```
A prior for Triage and the Diagnostician, not a diagnosis. `available: false` without a model or recent minutes.

### search_logs
```
Args:    query: str (matches any field; empty for all), service: str, severity: str? (minimum),
         minutes_ago: int = 60, max_results: int = 20
Returns: { results: [{timestamp, message, level}], total_matches, filters: {...} }
```

### get_recent_errors
```
Args:    service: str, minutes: int = 30, include_warnings: bool = true, max_results: int = 50
Returns: { results: [...], summary: { total_entries, by_level: { <level>: count } } }
```

### get_service_graph
```
Args:    none
Returns: { source: "traces" | "static", graph: { <caller>: [<callee>, ...] } }
Edges seen in the last 15 minutes between the demo's watched services (span names such as `redis` map to
`valkey-cart`), joined with the demo's known architecture so a call path quiet in that window is not lost.
"static" is the known architecture alone, used until traces have produced a graph (or when Managed Prometheus
cannot be read).
```

Thresholds: CPU 80 %, memory 85 %, error rate 10 %, p95 latency 500 ms (per-service where the demo's normal
latency differs, `backend/telemetry.py`), restarts 0.5 in 5 minutes.

---

## KubernetesMCP Server (mcp_servers/k8s_server.py)

Acts through the `sentinel` ServiceAccount ([its Role](../deploy/helm/sentinel/templates/rbac.yaml)): get/list
on pods, logs, events and ReplicaSets, patch on Deployments, delete on pods, in the demo namespace only. Locally it
uses `SENTINEL_KUBECONFIG` (`scripts/sentinel_kubeconfig.sh`); in a pod, the mounted token. Every action waits
up to `SENTINEL_ROLLOUT_WAIT` seconds (default 120) for the rollout and reports `success` or `in_progress`.
Every write tool takes `dry_run`: the API server validates the change (RBAC, admission, schema) without persisting
it and the tool returns `status: dry_run_ok`. The Executor dry-runs each action of a plan before running any.

| Tool | Risk | Description |
|------|------|-------------|
| `get_workload_status` | safe | Replicas (desired, ready, available), images, rollout conditions; per pod: phase, readiness, restarts, last termination reason (e.g. OOMKilled) |
| `get_rollout_history` | safe | Revisions newest first, each marked `deploy` (pod spec changed), `restart` or `initial`; `recent_deploy` when the last deploy is under 30 minutes old |
| `get_pod_logs` | safe | Last 1–500 lines of the service container, up to 3 pods; `previous` reads the last stopped instance |
| `get_events` | safe | Events of the Deployment, its ReplicaSets and pods in the last N minutes |
| `delete_pod` | safe | Replace one pod (the worst, unless named); refused unless another replica is ready |
| `restart_workload` | **risky** | Rolling restart of every pod (`kubectl rollout restart`) |
| `scale_workload` | **risky** | Set replicas, 1 to 5 |
| `rollback_workload` | **dangerous** | Back to the last revision whose pod spec differs (restarts of the bad revision are skipped) |

### Arguments
```
get_workload_status(service)
get_rollout_history(service)
get_pod_logs(service, tail_lines=100, previous=false)
get_events(service, minutes=30)
delete_pod(service, pod="", reason="", dry_run=false)
restart_workload(service, reason="", dry_run=false)
scale_workload(service, replicas, reason="", dry_run=false)
rollback_workload(service, reason="", dry_run=false)

Errors: { status: "failed", error: "Kubernetes API 403: forbidden by Sentinel's RBAC" | "... 404: not found" }
Refusals: { status: "refused", error: "..." }
```

---

## GitOpsMCP Server (mcp_servers/gitops_server.py)

Records every rollback as a pull request in the deployment repository (ADR-0008): a branch
`sentinel/rollback-<service>-<time>` that writes `deploy/rollbacks/<service>.json` (images now and after, reason,
incident) and a PR against the default branch. The rollback itself is `rollback_workload`, run right after it.
Needs `GITHUB_TOKEN` (contents and pull requests: write) and `SENTINEL_GITOPS_REPO` (`owner/name`); without them
the record is returned with `status: recorded` and no PR.

| Tool | Risk | Description |
|------|------|-------------|
| `open_rollback_pr` | **dangerous** | Branch, record file and pull request for a rollback; `dry_run` checks push access |

```
open_rollback_pr(service, reason="", incident_id="", from_images=[], to_images=[], dry_run=false)
Returns: { status: "success", pr_url, pr_number, branch, record } | { status: "recorded", record, pr_url: null }
```

---

## AlertMCP Server (mcp_servers/alert_server.py)

Simulated: nothing is sent outside Sentinel yet (Slack is planned for v2).

| Tool | Risk | Description |
|------|------|-------------|
| `send_notification` | safe | Send Slack/email/PagerDuty alert |
| `create_incident_ticket` | safe | Create incident tracking ticket |
| `get_on_call_engineer` | safe | Current on-call and escalation chain |

### send_notification
```
Args:
  channel: str      — "slack", "email", "pagerduty", or "all"
  message: str      — Notification content
  severity: str     — "low", "medium", "high", "critical"
  service: str?     — Related service
  incident_id: str? — Related incident

Returns: { notification_id, delivered_to, recipients: [...] }
```

### create_incident_ticket
```
Args:
  title: str           — Short incident title
  description: str     — Detailed description
  priority: str        — P1 (15min SLA) | P2 (1hr) | P3 (4hr) | P4 (24hr)
  service: str?        — Affected service
  assigned_to: str?    — Assignee (default: on-call)

Returns: { ticket: { id, title, priority, assigned_to, sla_response_minutes } }
```

### get_on_call_engineer
```
Args:
  team: str? — Team filter (optional)

Returns: { current_rotation: { primary, secondary }, escalation_chain: [...] }
```

---

## Risk Classification

Tiers come from `agents/tools.py`, never from the model (docs/v2/ARCHITECTURE.md, "Risk tiers"). The Strategist
drops actions whose tool is not in the table, and its approval gate holds back anything not tagged safe.

| Level | Tools | Agent Behavior |
|-------|-------|----------------|
| **safe** | all reads, notifications, tickets, `delete_pod` | Auto-execute |
| **risky** | `restart_workload`, `scale_workload` | Require human approval |
| **dangerous** | `rollback_workload`, `open_rollback_pr` | Require human approval; the PR records the rollback |

---

## Testing

```bash
# Unit tests for every tool (fake Google Cloud APIs and Kubernetes API)
uv run pytest tests/mcp_servers tests/backend/test_telemetry.py

# Manual smoke test during a GKE window (read-only on the cluster)
uv run python -m scripts.mcp_smoke

# Inspect a server with MCP Inspector
uv run --with "mcp[cli]<2" mcp dev mcp_servers/k8s_server.py
```
