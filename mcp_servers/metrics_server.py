"""
SentinelAI — MetricsMCP Server (LIVE)
Exposes the target system's metrics via MCP, read from Google Cloud (backend.telemetry, ADR-0005).

Tools:
  1. get_current_metrics  — Get latest metrics for a service
  2. get_metric_history   — Get time-series metric data
  3. detect_anomaly       — Check if a metric is anomalous vs thresholds
  4. get_recent_errors    — Get recent error logs (Cloud Logging)

Changes from original:
  - detect_anomaly now returns is_anomalous=True when service health is
    unknown/unreachable (was False, which masked dead-service scenarios)

Run:
  python -m mcp_servers.metrics_server
"""

import asyncio
import json
import logging

from mcp.server.fastmcp import FastMCP

from backend.telemetry import get_metric_history as read_metric_history
from backend.telemetry import get_service_health, search_logs, thresholds

logger = logging.getLogger(__name__)

mcp = FastMCP("SentinelAI-Metrics")


def _run(coro):
    """Run an async coroutine from a sync MCP tool function.

    FastMCP dispatches sync tools from within its own event loop, so plain
    asyncio.run() raises 'cannot be called from a running event loop'.
    We fall back to running the coroutine in a separate thread.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, coro)
            return future.result(timeout=15)
    else:
        return asyncio.run(coro)


@mcp.tool()
def get_current_metrics(service: str) -> str:
    """
    Get the most recent metrics snapshot for a specific service.

    Returns:
        JSON with the latest metric values and service health status.
    """
    try:
        health = _run(get_service_health(service))
    except Exception as e:
        return json.dumps(
            {
                "tool": "get_current_metrics",
                "error": str(e),
                "service": service,
            },
            indent=2,
        )

    return json.dumps(
        {
            "tool": "get_current_metrics",
            "service": service,
            "health_status": health.get("status", "unknown"),
            "metrics": {
                "cpu_percent": health.get("cpu_percent"),
                "memory_percent": health.get("memory_percent"),
                "response_time_ms": health.get("response_time_ms"),
                "error_rate": health.get("error_rate"),
            },
        },
        indent=2,
    )


@mcp.tool()
def get_metric_history(service: str, metric: str, minutes: int = 60) -> str:
    """
    Get time-series data for a specific metric over a time window.

    Args:
        service: Service name (e.g., 'checkout')
        metric: Metric name — one of: cpu_percent, memory_percent,
                response_time_ms, error_rate
        minutes: How many minutes of history to return (default: 60)
    """
    try:
        history = _run(read_metric_history(service, metric, minutes))
    except Exception as e:
        return json.dumps(
            {
                "tool": "get_metric_history",
                "error": str(e),
                "service": service,
                "metric": metric,
            },
            indent=2,
        )

    history.update({"tool": "get_metric_history", "service": service, "metric": metric})
    return json.dumps(history, indent=2)


@mcp.tool()
def detect_anomaly(service: str, metric: str) -> str:
    """
    Check if a specific metric is currently anomalous for a service.

    Compares against the service's thresholds (THRESHOLDS, with its own latency threshold).
    """
    threshold = thresholds(service).get(metric)

    try:
        health = _run(get_service_health(service))
    except Exception as e:
        logger.error("[METRICS_MCP] detect_anomaly error fetching health: %s", e)
        # CHANGED: Connection failure is itself an anomaly — the service is
        # likely down or severely degraded.
        return json.dumps(
            {
                "tool": "detect_anomaly",
                "service": service,
                "metric": metric,
                "is_anomalous": True,
                "severity": "critical",
                "evidence": {"current_value": None, "threshold": threshold},
                "message": f"Cannot reach service {service} to fetch health: {e}",
            },
            indent=2,
        )

    if not health or health.get("status") == "unknown":
        # CHANGED: Service unreachable or returning unknown status IS an anomaly.
        # Previously returned is_anomalous=False which masked dead-service scenarios.
        return json.dumps(
            {
                "tool": "detect_anomaly",
                "service": service,
                "metric": metric,
                "is_anomalous": True,
                "severity": "critical",
                "evidence": {"current_value": None, "threshold": threshold},
                "message": f"Cannot retrieve health data for {service} — service may be down or unreachable",
            },
            indent=2,
        )

    current_value = health.get(metric)
    if current_value is not None:
        current_value = float(current_value)

    anomalous = False
    severity = "normal"

    if threshold is not None and current_value is not None:
        if current_value >= threshold * 1.2:
            anomalous = True
            severity = "critical"
        elif current_value >= threshold:
            anomalous = True
            severity = "warning"

    evidence = {"current_value": current_value, "threshold": threshold}

    return json.dumps(
        {
            "tool": "detect_anomaly",
            "service": service,
            "metric": metric,
            "is_anomalous": anomalous,
            "anomalous": anomalous,
            "severity": severity,
            "evidence": evidence,
        },
        indent=2,
    )


@mcp.tool()
def get_recent_errors(service: str, minutes: int = 10) -> str:
    """
    Get recent error logs (severity ERROR and above) for a service from Cloud Logging.

    Returns:
        {
          "tool": "get_recent_errors",
          "service": service,
          "minutes": minutes,
          "error_count": N,
          "logs": [...]
        }
    """
    try:
        logs = _run(search_logs("", service, minutes, min_severity="ERROR"))
    except Exception as e:
        return json.dumps(
            {
                "tool": "get_recent_errors",
                "error": str(e),
                "service": service,
            },
            indent=2,
        )

    return json.dumps(
        {
            "tool": "get_recent_errors",
            "service": service,
            "minutes": minutes,
            "error_count": len(logs),
            "logs": logs,
        },
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()
