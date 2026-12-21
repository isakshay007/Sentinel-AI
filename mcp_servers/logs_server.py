"""
SentinelAI — LogsMCP Server (LIVE)
Exposes log search tools via MCP, backed by Cloud Logging (backend.telemetry, ADR-0005).

Tools:
  1. search_logs       — Search logs by query, severity, time range, service
  2. get_recent_errors — Get recent ERROR/WARN logs within a time window

Run:
  python -m mcp_servers.logs_server
"""

import asyncio
import json
import logging
from collections import Counter

from mcp.server.fastmcp import FastMCP

from backend.telemetry import search_logs as read_logs

logger = logging.getLogger(__name__)

# Initialize the MCP server
mcp = FastMCP("SentinelAI-Logs")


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
def search_logs(
    query: str,
    severity: str | None = None,
    service: str | None = None,
    minutes_ago: int = 60,
    max_results: int = 20,
) -> str:
    """
    Search a service's logs by keyword, minimum severity and time range (Cloud Logging).
    """
    if not service:
        # In this system logs are always scoped to a specific service
        return json.dumps(
            {
                "tool": "search_logs",
                "error": "service is required for live log search",
            },
            indent=2,
        )

    try:
        logs = _run(read_logs(query, service, minutes_ago, min_severity=severity, limit=max_results))
    except Exception as e:
        return json.dumps(
            {
                "tool": "search_logs",
                "error": str(e),
                "service": service,
            },
            indent=2,
        )

    results = logs[:max_results]

    return json.dumps(
        {
            "tool": "search_logs",
            "query": query,
            "filters": {
                "severity": severity,
                "service": service,
                "minutes_ago": minutes_ago,
            },
            "total_matches": len(results),
            "results": results,
        },
        indent=2,
    )


@mcp.tool()
def get_recent_errors(
    minutes: int = 30,
    service: str | None = None,
    include_warnings: bool = True,
    max_results: int = 50,
) -> str:
    """
    Get recent ERROR (and optionally WARNING) log entries from Cloud Logging.
    """
    if not service:
        return json.dumps(
            {
                "tool": "get_recent_errors",
                "error": "service is required for live log search",
            },
            indent=2,
        )

    try:
        floor = "WARNING" if include_warnings else "ERROR"
        logs = _run(read_logs("", service, minutes, min_severity=floor, limit=max_results))
    except Exception as e:
        return json.dumps(
            {
                "tool": "get_recent_errors",
                "error": str(e),
                "service": service,
            },
            indent=2,
        )

    filtered = logs[:max_results]

    return json.dumps(
        {
            "tool": "get_recent_errors",
            "time_window_minutes": minutes,
            "service_filter": service,
            "include_warnings": include_warnings,
            "summary": {
                "total_entries": len(filtered),
                "by_service": {service: dict(Counter(e.get("level", "INFO") for e in filtered))},
            },
            "results": filtered,
        },
        indent=2,
    )


if __name__ == "__main__":
    mcp.run()
