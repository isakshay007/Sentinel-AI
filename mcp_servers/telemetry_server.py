"""
SentinelAI — Telemetry MCP server: metrics, logs and the service graph of the target system.

One server for everything the agents read about the demo's behaviour, all from Google Cloud (ADR-0005):
Managed Prometheus for metrics, Cloud Logging for logs, the traces' service graph for who calls whom. Read-only;
every tool is SAFE. Tools are async: FastMCP awaits them on its own loop.

Tools:
  get_current_metrics   latest health snapshot of a service
  get_metric_history    one metric over the last minutes, with a summary
  detect_anomaly        whether the champion ML detector sees one metric of a service as anomalous now
  classify_incident     what kind of fault a service's last minutes look like, and the expected time to recover
  search_logs           a service's logs by keyword, severity and time
  get_recent_errors     a service's recent ERROR (and WARNING) logs
  get_service_graph     the dependency graph (traces, else the demo's known architecture)

Run:
  python -m mcp_servers.telemetry_server
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any

from mcp.server.fastmcp import FastMCP

from backend import detection, telemetry

logger = logging.getLogger(__name__)

mcp = FastMCP("SentinelAI-Telemetry")

METRICS = ("cpu_percent", "memory_percent", "response_time_ms", "error_rate", "restarts")


def _out(tool: str, **fields: Any) -> str:
    return json.dumps({"tool": tool, **fields}, indent=2, default=str)


@mcp.tool()
async def get_current_metrics(service: str, window_minutes: int = 5) -> str:
    """Latest metrics of one service: CPU and memory percent of its limit, p95 latency (ms), error rate,
    container restarts in the last minutes, whether it has an available replica (up), and a health status
    (healthy, warning, critical, or unknown when there is no telemetry). `window_minutes` (1-15, default 5) is
    how far back latency, errors and restarts look: a short one shows only what happened since a change."""
    try:
        if window_minutes == 5:
            health = await telemetry.get_service_health(service)
        else:
            health = await telemetry.get_service_health(service, window_minutes)
    except Exception as e:
        return _out("get_current_metrics", service=service, error=str(e))
    return _out(
        "get_current_metrics",
        service=service,
        health_status=health.get("status", "unknown"),
        up=health.get("up"),
        metrics={m: health.get(m) for m in METRICS},
        thresholds=telemetry.thresholds(service),
    )


@mcp.tool()
async def get_metric_history(service: str, metric: str, minutes: int = 60) -> str:
    """One metric of a service over the last `minutes`: the samples and a summary (first, last, min, max,
    trend). metric: cpu_percent, memory_percent, response_time_ms, error_rate or restarts."""
    try:
        history = await telemetry.get_metric_history(service, metric, minutes)
    except Exception as e:
        return _out("get_metric_history", service=service, metric=metric, error=str(e))
    return _out("get_metric_history", service=service, metric=metric, **history)


@mcp.tool()
async def detect_anomaly(service: str, metric: str) -> str:
    """Whether one metric of a service is part of an anomaly now, by the champion ML detector (P4-T3): the
    detector scores the service's last minutes; the metric is anomalous when that score is over the detector's
    threshold and the metric moved (past its normal plus 3 spreads, the evidence threshold). Critical when the
    score is 1.5x the threshold, or for a restart. No telemetry at all counts as anomalous (critical): a dead
    service sends nothing."""

    def unreadable(message: str) -> str:
        return _out(
            "detect_anomaly",
            service=service,
            metric=metric,
            is_anomalous=True,
            severity="critical",
            evidence={"current_value": None, "threshold": None},
            message=message,
        )

    try:
        health = await telemetry.get_service_health(service)
        if health.get("status") == "unknown":
            return unreadable(f"No telemetry from {service}: it may be down")
        seen = await detection.assess(service)
    except Exception as e:
        return unreadable(f"Cannot read {service}'s telemetry: {e}")
    if seen is None:
        return unreadable(f"No recent minutes from {service}: it may be down")
    det, verdict = seen["detector"], seen["verdict"]
    moved = {a["metric"]: a for a in seen["anomalies"]}.get(metric)
    value = health.get(metric)
    return _out(
        "detect_anomaly",
        service=service,
        metric=metric,
        is_anomalous=moved is not None,
        severity=moved["severity"] if moved else "normal",
        evidence={
            "current_value": float(value) if value is not None else None,
            "threshold": det.limit(metric, service),
            "detector": det.name,
            "score": round(verdict.score, 4),
            "detector_threshold": round(det.threshold, 4),
        },
    )


@mcp.tool()
async def classify_incident(service: str) -> str:
    """What kind of fault a service's last minutes look like (P4-T4): probabilities over service_down,
    cpu_overload, memory_leak, latency_spike, error_rate_spike and bad_deployment from a LightGBM classifier
    trained on injected faults, the features that pushed the answer most (SHAP), and the expected seconds from
    now to recovery. A prior to weigh against the evidence, not a diagnosis."""
    try:
        telemetry.check_service(service)
        out = await detection.classify(service)
    except Exception as e:
        return _out("classify_incident", service=service, available=False, error=str(e))
    if out is None:
        return _out("classify_incident", service=service, available=False, message="no model or no recent minutes")
    return _out("classify_incident", service=service, available=True, **out)


@mcp.tool()
async def search_logs(
    query: str,
    service: str,
    severity: str | None = None,
    minutes_ago: int = 60,
    max_results: int = 20,
) -> str:
    """A service's log entries containing `query` (empty: all), at or above `severity` (DEBUG, INFO, WARNING,
    ERROR), from the last `minutes_ago` minutes, newest first (Cloud Logging)."""
    try:
        logs = await telemetry.search_logs(query, service, minutes_ago, min_severity=severity, limit=max_results)
    except Exception as e:
        return _out("search_logs", service=service, error=str(e))
    results = logs[:max_results]
    return _out(
        "search_logs",
        query=query,
        filters={"severity": severity, "service": service, "minutes_ago": minutes_ago},
        total_matches=len(results),
        results=results,
    )


@mcp.tool()
async def get_recent_errors(
    service: str, minutes: int = 30, include_warnings: bool = True, max_results: int = 50
) -> str:
    """A service's ERROR (and, by default, WARNING) log entries from the last `minutes`, with counts per level."""
    floor = "WARNING" if include_warnings else "ERROR"
    try:
        logs = await telemetry.search_logs("", service, minutes, min_severity=floor, limit=max_results)
    except Exception as e:
        return _out("get_recent_errors", service=service, error=str(e))
    results = logs[:max_results]
    return _out(
        "get_recent_errors",
        service=service,
        time_window_minutes=minutes,
        include_warnings=include_warnings,
        summary={"total_entries": len(results), "by_level": dict(Counter(e.get("level", "INFO") for e in results))},
        results=results,
    )


@mcp.tool()
async def get_service_graph() -> str:
    """Which service calls which: {caller: [callees]}. From the traces' service graph over the last 15
    minutes when it has data (source: traces), else the demo's known architecture (source: static)."""
    graph, source = await telemetry.service_graph()
    return _out("get_service_graph", source=source, graph=graph)


if __name__ == "__main__":
    mcp.run()
