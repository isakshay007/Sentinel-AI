"""Each MCP server exposes exactly the tools the agents call, with the documented parameters."""

import pytest

from agents import tools
from mcp_servers import alert_server, gitops_server, k8s_server, telemetry_server

EXPECTED = {
    telemetry_server: {
        "get_current_metrics",
        "get_metric_history",
        "detect_anomaly",
        "classify_incident",
        "search_logs",
        "get_recent_errors",
        "get_service_graph",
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
    gitops_server: {"open_rollback_pr"},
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
    tools_by_name = {t.name: t for t in await k8s_server.mcp.list_tools()}
    assert tools_by_name["scale_workload"].inputSchema["required"] == ["service", "replicas"]
    assert tools_by_name["restart_workload"].inputSchema["required"] == ["service"]


@pytest.mark.anyio
async def test_registry_matches_what_the_servers_expose() -> None:
    """Every tool in agents/tools.py exists on the server it is routed to, so nothing is routed to nowhere."""
    servers = {m.__name__: m for m in EXPECTED}
    for name, tool in tools.TOOLS.items():
        exposed = {t.name for t in await servers[tool.server].mcp.list_tools()}
        assert name in exposed, f"{name} is not served by {tool.server}"
    assert set(tools.TOOLS) >= tools.ACTIONS


@pytest.mark.anyio
async def test_every_action_can_be_dry_run() -> None:
    """The Executor dry-runs each action of a plan before running any (P3-T8)."""
    servers = {m.__name__: m for m in EXPECTED}
    for name in tools.ACTIONS:
        exposed = {t.name: t for t in await servers[tools.server(name)].mcp.list_tools()}
        assert "dry_run" in exposed[name].inputSchema["properties"], name


def test_servers_start_with_the_callers_environment(monkeypatch) -> None:
    """The MCP client's default environment drops SENTINEL_KUBECONFIG and the Google Cloud settings."""
    monkeypatch.setenv("SENTINEL_KUBECONFIG", "sentinel-kubeconfig")
    monkeypatch.setenv("SENTINEL_GCP_PROJECT", "p")
    params = tools.server_params("mcp_servers.k8s_server")
    assert params.args == ["-m", "mcp_servers.k8s_server"]
    assert params.env is not None
    assert params.env["SENTINEL_KUBECONFIG"] == "sentinel-kubeconfig"
    assert params.env["SENTINEL_GCP_PROJECT"] == "p"
