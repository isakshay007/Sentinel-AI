"""
SentinelAI — MCP Server Integration Tests
Tests all 4 MCP servers by connecting as a client, listing tools,
and calling each tool with realistic parameters.

Run:
  uv run python -m scripts.mcp_smoke   (manual, during a GKE window: needs SENTINEL_GCP_PROJECT and
                                        SENTINEL_KUBECONFIG; not part of pytest)
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Server configurations
SERVERS = {
    "LogsMCP": {
        "command": sys.executable,
        "args": ["-m", "mcp_servers.logs_server"],
        "test_calls": [
            {
                "tool": "search_logs",
                "args": {"query": "error", "severity": "ERROR", "service": "checkout", "minutes_ago": 120},
                "description": "Search for ERROR logs",
            },
            {
                "tool": "get_recent_errors",
                "args": {"minutes": 60, "service": "checkout", "include_warnings": True},
                "description": "Get recent errors and warnings",
            },
        ],
    },
    "MetricsMCP": {
        "command": sys.executable,
        "args": ["-m", "mcp_servers.metrics_server"],
        "test_calls": [
            {
                "tool": "get_current_metrics",
                "args": {"service": "checkout"},
                "description": "Get current checkout metrics",
            },
            {
                "tool": "get_metric_history",
                "args": {"service": "checkout", "metric": "memory_percent", "minutes": 120},
                "description": "Get memory history for checkout",
            },
            {
                "tool": "detect_anomaly",
                "args": {"service": "checkout", "metric": "memory_percent"},
                "description": "Check memory anomaly on checkout",
            },
        ],
    },
    "KubernetesMCP": {
        "command": sys.executable,
        "args": ["-m", "mcp_servers.k8s_server"],
        "test_calls": [  # read-only: a smoke test changes nothing on the cluster
            {
                "tool": "get_workload_status",
                "args": {"service": "checkout"},
                "description": "Get checkout's Deployment and pods",
            },
            {
                "tool": "get_rollout_history",
                "args": {"service": "checkout"},
                "description": "Get checkout's revisions",
            },
            {
                "tool": "get_events",
                "args": {"service": "payment", "minutes": 30},
                "description": "Get payment's recent events",
            },
        ],
    },
    "AlertMCP": {
        "command": sys.executable,
        "args": ["-m", "mcp_servers.alert_server"],
        "test_calls": [
            {"tool": "get_on_call_engineer", "args": {}, "description": "Get current on-call info"},
            {
                "tool": "send_notification",
                "args": {
                    "channel": "slack",
                    "message": "Integration test: memory leak detected in checkout",
                    "severity": "high",
                    "service": "checkout",
                },
                "description": "Send Slack notification",
            },
            {
                "tool": "create_incident_ticket",
                "args": {
                    "title": "Memory leak in checkout",
                    "description": "Memory usage climbing steadily. Currently at 95%.",
                    "priority": "P1",
                    "service": "checkout",
                },
                "description": "Create P1 incident ticket",
            },
        ],
    },
}


async def test_server(name: str, config: dict) -> dict:
    """Test a single MCP server by connecting, listing tools, and calling them."""
    print(f"\n{'=' * 60}")
    print(f"  Testing: {name}")
    print(f"{'=' * 60}")

    results = {
        "server": name,
        "status": "unknown",
        "tools_discovered": [],
        "test_results": [],
        "errors": [],
    }

    server_params = StdioServerParameters(command=config["command"], args=config["args"], env=dict(os.environ))

    try:
        async with stdio_client(server_params) as (read, write), ClientSession(read, write) as session:
            # Initialize
            await session.initialize()
            print(f"  ✓ Connected to {name}")

            # List tools
            tools_response = await session.list_tools()
            tools = tools_response.tools
            results["tools_discovered"] = [{"name": t.name, "description": t.description[:80]} for t in tools]
            print(f"  ✓ Discovered {len(tools)} tools:")
            for t in tools:
                print(f"      • {t.name}: {t.description[:60]}...")

            # Call each test tool
            for test in config["test_calls"]:
                tool_name = test["tool"]
                tool_args = test["args"]
                desc = test["description"]

                try:
                    result = await session.call_tool(tool_name, tool_args)

                    # Parse the response
                    response_text = ""
                    for content in result.content:
                        if hasattr(content, "text"):
                            response_text = content.text

                    response_data = json.loads(response_text)
                    has_error = "error" in response_data

                    status = "FAIL" if has_error else "PASS"
                    icon = "✗" if has_error else "✓"

                    print(f"  {icon} {desc}: {status}")

                    if has_error:
                        print(f"      Error: {response_data['error']}")

                    results["test_results"].append(
                        {
                            "tool": tool_name,
                            "description": desc,
                            "status": status,
                            "response_preview": str(response_data)[:200],
                        }
                    )

                except Exception as e:
                    print(f"  ✗ {desc}: EXCEPTION — {e}")
                    results["test_results"].append(
                        {
                            "tool": tool_name,
                            "description": desc,
                            "status": "EXCEPTION",
                            "error": str(e),
                        }
                    )
                    results["errors"].append(str(e))

        results["status"] = "passed" if not results["errors"] else "failed"

    except Exception as e:
        print(f"  ✗ Failed to connect: {e}")
        results["status"] = "connection_failed"
        results["errors"].append(str(e))

    return results


async def run_all_tests():
    """Test all MCP servers sequentially."""
    print("\n╔══════════════════════════════════════════════╗")
    print("║   SentinelAI — MCP Server Integration Tests  ║")
    print("╚══════════════════════════════════════════════╝")

    all_results = []
    total_tools = 0
    total_tests = 0
    total_passed = 0

    for name, config in SERVERS.items():
        result = await test_server(name, config)
        all_results.append(result)
        total_tools += len(result["tools_discovered"])
        for tr in result["test_results"]:
            total_tests += 1
            if tr["status"] == "PASS":
                total_passed += 1

    # Summary
    print(f"\n{'=' * 60}")
    print("  SUMMARY")
    print(f"{'=' * 60}")
    print(f"  Servers tested:  {len(all_results)}")
    print(f"  Tools discovered: {total_tools}")
    print(f"  Tests run:       {total_tests}")
    print(f"  Tests passed:    {total_passed}/{total_tests}")

    for r in all_results:
        icon = "✓" if r["status"] == "passed" else "✗"
        tools = len(r["tools_discovered"])
        print(f"  {icon} {r['server']}: {tools} tools — {r['status']}")

    # Save results
    output_path = Path("tests/results/mcp_integration_test.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(output_path.write_text, json.dumps(all_results, indent=2))
    print(f"\n  Results saved to {output_path}")

    if total_passed == total_tests:
        print("\n  🎉 All tests passed!")
    else:
        print(f"\n  ⚠️  {total_tests - total_passed} test(s) failed")

    return all_results


if __name__ == "__main__":
    asyncio.run(run_all_tests())
