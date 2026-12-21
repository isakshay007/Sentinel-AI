# SentinelAI — MCP Tools Reference

## Overview

SentinelAI uses 4 MCP servers exposing 17 tools (16 distinct names; `get_recent_errors` exists on both Logs and
Metrics) that agents call over the Model Context Protocol. Each server runs as a stdio subprocess.

```
┌─────────────────────────────────────────────────────────┐
│                    Agent (MCP Client)                   │
│     Strategist / Executor route via agents/tools.py     │
└────┬──────────┬──────────────┬──────────────┬───────────┘
     │          │              │              │
     ▼          ▼              ▼              ▼
┌─────────┐ ┌──────────┐ ┌──────────────┐ ┌──────────┐
│ LogsMCP │ │MetricsMCP│ │KubernetesMCP │ │ AlertMCP │
│ 2 tools │ │ 4 tools  │ │   8 tools    │ │ 3 tools  │
└─────────┘ └──────────┘ └──────────────┘ └──────────┘
   Cloud       Managed      Kubernetes API   simulated
  Logging    Prometheus     (sentinel SA)
```

`agents/tools.py` is the single table of tool → server and tool → risk tier. Every `service` argument must be a
Kubernetes name (`[a-z0-9-]`, at most 63 characters) before it reaches PromQL, a log filter or the API.

---

## LogsMCP Server (mcp_servers/logs_server.py)

Reads Cloud Logging: entries from the service's containers in the demo namespace (`resource.type="k8s_container"`).
GKE marks stderr ERROR and stdout INFO unless the line is JSON with its own severity.

| Tool | Risk | Description |
|------|------|-------------|
| `search_logs` | safe | Search a service's logs by keyword, minimum severity and time range |
| `get_recent_errors` | safe | Recent ERROR (and optionally WARNING) entries, counted by level |

### search_logs
```
Args:
  query: str          — Search term (quoted; matches any field)
  severity: str?      — Minimum severity: DEBUG, INFO, NOTICE, WARNING (or WARN), ERROR, CRITICAL, ...
  service: str        — Service name (required)
  minutes_ago: int    — Time window (default: 60)
  max_results: int    — Max entries (default: 20)

Returns: { results: [{timestamp, message, level}], total_matches, filters: {...} }
```

### get_recent_errors
```
Args:
  minutes: int           — Time window (default: 30)
  service: str           — Service name (required)
  include_warnings: bool — WARNING and above instead of ERROR and above (default: true)
  max_results: int       — Max entries (default: 50)

Returns: { results: [...], summary: { total_entries, by_service: { <service>: { <level>: count } } } }
```

---

## MetricsMCP Server (mcp_servers/metrics_server.py)

PromQL on Managed Service for Prometheus (`backend/telemetry.py`). Error rate and p95 latency come from the
collector's span metrics (server spans), CPU and memory from GKE's container metrics as a percentage of the
container's limit (or request when it has none).

| Tool | Risk | Description |
|------|------|-------------|
| `get_current_metrics` | safe | Latest CPU %, memory %, p95 latency (ms) and error rate for a service |
| `get_metric_history` | safe | A metric over time with trend and statistics |
| `detect_anomaly` | safe | Threshold check for one metric (critical at 1.2× the threshold) |
| `get_recent_errors` | safe | ERROR-and-above log entries for a service |

### get_current_metrics
```
Args:
  service: str — Service name

Returns: { service, health_status, metrics: { cpu_percent, memory_percent, response_time_ms, error_rate } }
```

### get_metric_history
```
Args:
  service: str    — Service name
  metric: str     — cpu_percent | memory_percent | response_time_ms | error_rate
  minutes: int    — Time window (default: 60)

Returns: { data_points, trend, values: [[timestamp, value]...], min, max, avg,
           statistics: { trend, change_percent, min, max, latest } }
```

### detect_anomaly
```
Args:
  service: str    — Service name
  metric: str     — Metric to check

Returns: { is_anomalous, severity: "normal"|"warning"|"critical", evidence: { current_value, threshold } }
Unknown or unreachable health counts as a critical anomaly.
```

Thresholds: CPU 80 %, memory 85 %, error rate 10 %, p95 latency 500 ms (the S2 SLO threshold).

---

## KubernetesMCP Server (mcp_servers/k8s_server.py)

Acts through the `sentinel` ServiceAccount ([deploy/k8s/rbac](../deploy/k8s/rbac/sentinel-rbac.yaml)): get/list
on pods, logs, events and ReplicaSets, patch on Deployments, delete on pods, in the demo namespace only. Locally it
uses `SENTINEL_KUBECONFIG` (`scripts/sentinel_kubeconfig.sh`); in a pod, the mounted token. Every action waits
up to `SENTINEL_ROLLOUT_WAIT` seconds (default 120) for the rollout and reports `success` or `in_progress`.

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
delete_pod(service, pod="", reason="")
restart_workload(service, reason="")
scale_workload(service, replicas, reason="")
rollback_workload(service, reason="")

Errors: { status: "failed", error: "Kubernetes API 403: forbidden by Sentinel's RBAC" | "... 404: not found" }
Refusals: { status: "refused", error: "..." }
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
| **dangerous** | `rollback_workload` | Require human approval; GitOps pull request planned (P2-T7) |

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
