"""Which MCP server serves each tool, and each tool's risk tier (docs/v2/ARCHITECTURE.md, "Risk tiers").

One table for the Strategist, the Executor and the approval API. Safe tools run without approval; risky and
dangerous ones wait for a human. A tool that is not listed has no tier and is never run (fail closed).
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from mcp import StdioServerParameters

SAFE, RISKY, DANGEROUS = "safe", "risky", "dangerous"


@dataclass(frozen=True)
class Tool:
    server: str  # module run as the MCP server
    tier: str


_K8S = "mcp_servers.k8s_server"
_ALERT = "mcp_servers.alert_server"
_TELEMETRY = "mcp_servers.telemetry_server"
_GITOPS = "mcp_servers.gitops_server"

TOOLS: dict[str, Tool] = {
    # Kubernetes (deploy/helm/sentinel/templates/rbac.yaml limits what these can touch)
    "get_workload_status": Tool(_K8S, SAFE),
    "get_rollout_history": Tool(_K8S, SAFE),
    "get_pod_logs": Tool(_K8S, SAFE),
    "get_events": Tool(_K8S, SAFE),
    "delete_pod": Tool(_K8S, SAFE),  # one pod of a replicated Deployment; the server refuses otherwise
    "restart_workload": Tool(_K8S, RISKY),
    "scale_workload": Tool(_K8S, RISKY),
    "rollback_workload": Tool(_K8S, DANGEROUS),
    # GitOps: the pull request that records a rollback (ADR-0008)
    "open_rollback_pr": Tool(_GITOPS, DANGEROUS),
    # Notifications and tickets
    "send_notification": Tool(_ALERT, SAFE),
    "create_incident_ticket": Tool(_ALERT, SAFE),
    "get_on_call_engineer": Tool(_ALERT, SAFE),
    # Telemetry (metrics, logs, service graph)
    "get_current_metrics": Tool(_TELEMETRY, SAFE),
    "get_metric_history": Tool(_TELEMETRY, SAFE),
    "detect_anomaly": Tool(_TELEMETRY, SAFE),
    "classify_incident": Tool(_TELEMETRY, SAFE),
    "search_logs": Tool(_TELEMETRY, SAFE),
    "get_recent_errors": Tool(_TELEMETRY, SAFE),
    "get_service_graph": Tool(_TELEMETRY, SAFE),
}

# Actions that change the target system (as opposed to reading it or telling people).
REMEDIATIONS = frozenset({"delete_pod", "restart_workload", "scale_workload", "rollback_workload"})
# Every action a plan may hold; each takes ``dry_run`` and is dry-run by the Executor before it runs.
ACTIONS = REMEDIATIONS | {"open_rollback_pr"}

MAX_REPLICAS = 5


def server(tool: str) -> str | None:
    t = TOOLS.get(tool)
    return t.server if t else None


def tier(tool: str) -> str | None:
    t = TOOLS.get(tool)
    return t.tier if t else None


def requires_approval(tool: str) -> bool:
    """True for risky, dangerous and unknown tools."""
    return tier(tool) != SAFE


def server_params(module: str) -> StdioServerParameters:
    """How to start one of Sentinel's own MCP servers. They get the caller's environment (Google Cloud project
    and credentials, SENTINEL_KUBECONFIG): the MCP client's default passes only HOME, PATH and a few others."""
    return StdioServerParameters(command=sys.executable, args=["-m", module], env=dict(os.environ))
