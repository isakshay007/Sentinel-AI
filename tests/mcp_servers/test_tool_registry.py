"""Each MCP server exposes exactly the tools the agents call, with the documented parameters."""

import pytest

from mcp_servers import alert_server, infra_server, k8s_server, logs_server, metrics_server

EXPECTED = {
    metrics_server: {"get_current_metrics", "get_metric_history", "detect_anomaly", "get_recent_errors"},
    logs_server: {"search_logs", "get_recent_errors"},
    infra_server: {
        "restart_service",
        "scale_service",
        "get_deployment_history",
        "get_container_status",
        "flush_cache",
    },
    k8s_server: {
        "get_workload_status",
        "get_rollout_history",
        "get_pod_logs",
        "get_events",
        "delete_pod",
        "restart_workload",
        "scale_workload",
        "rollback_workload",
    },
    alert_server: {"send_notification", "create_incident_ticket", "get_on_call_engineer"},
}


@pytest.mark.anyio
@pytest.mark.parametrize("server", list(EXPECTED), ids=lambda m: m.__name__.rsplit(".", 1)[-1])
async def test_server_registers_expected_tools(server) -> None:
    tools = await server.mcp.list_tools()
    assert {t.name for t in tools} == EXPECTED[server]
    for tool in tools:
        assert tool.description, f"{tool.name} has no description for the agent to read"


@pytest.mark.anyio
async def test_required_parameters_are_declared() -> None:
    tools = {t.name: t for t in await infra_server.mcp.list_tools()}
    assert tools["scale_service"].inputSchema["required"] == ["service", "replicas"]
    assert tools["restart_service"].inputSchema["required"] == ["service"]
