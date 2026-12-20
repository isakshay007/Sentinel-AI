"""Executor: tool dispatch to MCP servers, the Redis post-restart cache flush, failure reporting and the CLI pipeline."""

import asyncio

import pytest
from mcp.types import TextContent

from agents import executor
from tests.agents.fakes import FakeStdio


class FakeSyncMCP:
    """Replaces ``executor._call_mcp_sync``; replies per tool, an exception reply is raised."""

    def __init__(self, replies: dict | None = None) -> None:
        self.replies = replies or {}
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, server_module: str, tool_name: str, args: dict) -> dict:
        self.calls.append((server_module, tool_name, args))
        reply = self.replies.get(tool_name, {"status": "ok"})
        if isinstance(reply, BaseException):
            raise reply
        return reply


@pytest.fixture
def sync_mcp(monkeypatch):
    def install(replies: dict | None = None) -> FakeSyncMCP:
        fake = FakeSyncMCP(replies)
        monkeypatch.setattr(executor, "_call_mcp_sync", fake)
        return fake

    return install


# ── execute_single_tool ────────────────────────────────────────────────────────


def test_unknown_tool_fails_without_calling_mcp(sync_mcp):
    mcp = sync_mcp()
    assert executor.execute_single_tool("rm_rf", {}) == {"error": "Unknown tool: rm_rf", "status": "failed"}
    assert mcp.calls == []


@pytest.mark.parametrize(
    ("tool", "server"),
    [
        ("restart_service", "mcp_servers.infra_server"),
        ("scale_service", "mcp_servers.infra_server"),
        ("flush_cache", "mcp_servers.infra_server"),
        ("get_container_status", "mcp_servers.infra_server"),
        ("get_deployment_history", "mcp_servers.infra_server"),
        ("send_notification", "mcp_servers.alert_server"),
        ("create_incident_ticket", "mcp_servers.alert_server"),
    ],
)
def test_known_tool_dispatches_to_its_server(sync_mcp, tool, server):
    mcp = sync_mcp({tool: {"status": "done", "tool": tool}})
    out = executor.execute_single_tool(tool, {"service": "user-service"})
    assert out == {"status": "completed", "result": {"status": "done", "tool": tool}}
    assert mcp.calls == [(server, tool, {"service": "user-service"})]


def test_redis_restart_also_flushes_cache(sync_mcp):
    mcp = sync_mcp({"restart_service": {"status": "restarted"}, "flush_cache": {"status": "flushed"}})
    out = executor.execute_single_tool("restart_service", {"service": "redis"})
    assert out == {
        "status": "completed",
        "result": {"primary": {"status": "restarted"}, "post_flush_cache": {"status": "flushed"}},
    }
    assert [c[1] for c in mcp.calls] == ["restart_service", "flush_cache"]


def test_non_redis_restart_does_not_flush(sync_mcp):
    mcp = sync_mcp()
    executor.execute_single_tool("restart_service", {"service": "user-service"})
    assert [c[1] for c in mcp.calls] == ["restart_service"]


def test_failed_cache_flush_is_reported_but_restart_still_completes(sync_mcp):
    sync_mcp({"restart_service": {"status": "restarted"}, "flush_cache": TimeoutError("flush hung")})
    out = executor.execute_single_tool("restart_service", {"service": "redis"})
    assert out["status"] == "completed"
    assert out["result"]["post_flush_cache"] == {"status": "failed", "error": "flush hung"}


def test_exception_from_transport_marks_tool_failed(sync_mcp):
    sync_mcp({"scale_service": TimeoutError("30s timeout")})
    assert executor.execute_single_tool("scale_service", {}) == {"error": "30s timeout", "status": "failed"}


def test_mcp_error_payload_is_currently_reported_as_completed(sync_mcp):
    """Documents current behaviour: _call_mcp_sync swallows errors into a dict, so execute_single_tool says
    'completed' even though the tool never ran. See the xfail below for the expected behaviour."""
    sync_mcp({"restart_service": {"error": "Connection closed", "tool": "restart_service"}})
    out = executor.execute_single_tool("restart_service", {"service": "user-service"})
    assert out["status"] == "completed"
    assert out["result"]["error"] == "Connection closed"


@pytest.mark.xfail(
    strict=True,
    reason="executor.py:99 returns status=completed even when the MCP call returned an error payload, "
    "so an approved restart that never ran is shown as done",
)
def test_mcp_error_payload_marks_tool_failed(sync_mcp):
    sync_mcp({"restart_service": {"error": "Connection closed", "tool": "restart_service"}})
    out = executor.execute_single_tool("restart_service", {"service": "user-service"})
    assert out["status"] == "failed"


# ── _call_mcp_sync (real helper, fake transport) ──────────────────────────────


def test_call_mcp_sync_without_running_loop(monkeypatch):
    stdio = FakeStdio(content=[TextContent(type="text", text='{"status": "restarted"}')])
    monkeypatch.setattr(executor, "stdio_client", stdio.stdio_client)
    monkeypatch.setattr(executor, "ClientSession", stdio.client_session)

    out = executor._call_mcp_sync("mcp_servers.infra_server", "restart_service", {"service": "x"})

    assert out == {"status": "restarted"}
    assert stdio.server_args == [["-m", "mcp_servers.infra_server"]]
    assert stdio.tool_calls == [("restart_service", {"service": "x"})]


def test_call_mcp_sync_inside_running_loop_uses_worker_thread(monkeypatch):
    stdio = FakeStdio(content=[TextContent(type="text", text='{"status": "scaled"}')])
    monkeypatch.setattr(executor, "stdio_client", stdio.stdio_client)
    monkeypatch.setattr(executor, "ClientSession", stdio.client_session)

    async def from_async_code() -> dict:
        return executor._call_mcp_sync("mcp_servers.infra_server", "scale_service", {"replicas": 3})

    assert asyncio.run(from_async_code()) == {"status": "scaled"}


def test_call_mcp_sync_transport_error_becomes_error_dict(monkeypatch):
    stdio = FakeStdio(fail=FileNotFoundError("python not found"))
    monkeypatch.setattr(executor, "stdio_client", stdio.stdio_client)
    out = executor._call_mcp_sync("mcp_servers.infra_server", "flush_cache", {})
    assert out == {"error": "python not found", "tool": "flush_cache"}


# ── execute_actions ────────────────────────────────────────────────────────────


def test_execute_actions_runs_each_action_in_order(sync_mcp):
    mcp = sync_mcp({"scale_service": TimeoutError("slow")})
    actions = [
        {"tool": "send_notification", "tool_args": {"channel": "all"}},
        {"tool": "scale_service", "tool_args": {"replicas": 3}},
        {"tool": "drop_table"},
    ]
    out = executor.execute_actions("user-service", actions, incident_type="memory_leak", severity="critical")

    assert [c[1] for c in mcp.calls] == ["send_notification", "scale_service"]
    assert out["status"] == "completed"
    assert out["incident_type"] == "memory_leak"
    assert out["service"] == "user-service"
    assert out["tasks_executed"] == 3
    assert [(r["tool"], r["status"]) for r in out["results"]] == [
        ("send_notification", "completed"),
        ("scale_service", "failed"),
        ("drop_table", "failed"),
    ]
    assert "timestamp" in out


# ── full_pipeline_with_execution ──────────────────────────────────────────────


@pytest.mark.anyio
async def test_full_pipeline_with_execution_stops_without_strategy(monkeypatch, sync_mcp):
    from agents import strategist

    pipeline_out = {"watcher": {}, "diagnostician": None, "strategist": None}

    async def fake_full_pipeline(service, scenario):
        return pipeline_out

    monkeypatch.setattr(strategist, "full_pipeline", fake_full_pipeline)
    mcp = sync_mcp()

    assert await executor.full_pipeline_with_execution("user-service") is pipeline_out
    assert mcp.calls == []


@pytest.mark.anyio
async def test_full_pipeline_with_execution_runs_approved_then_pending(monkeypatch, sync_mcp):
    """The CLI path executes pending (risky) actions too, without a human approval step."""
    from agents import strategist

    strat = {
        "approved_actions": [{"tool": "send_notification", "tool_args": {"channel": "all"}}],
        "pending_actions": [{"tool": "restart_service", "tool_args": {"service": "user-service"}}],
    }

    async def fake_full_pipeline(service, scenario):
        return {
            "watcher": {"severity": "critical"},
            "diagnostician": {"root_cause": "Leak", "diagnosis": {"root_cause_category": "memory_leak"}},
            "strategist": strat,
        }

    monkeypatch.setattr(strategist, "full_pipeline", fake_full_pipeline)
    mcp = sync_mcp()

    out = await executor.full_pipeline_with_execution("user-service", "memory_leak")

    assert [c[1] for c in mcp.calls] == ["send_notification", "restart_service"]
    assert out["executor"]["incident_type"] == "memory_leak"
    assert out["executor"]["tasks_executed"] == 2
    assert out["strategist"] is strat


@pytest.mark.anyio
async def test_full_pipeline_with_execution_without_diagnosis_uses_scenario(monkeypatch, sync_mcp):
    from agents import strategist

    async def fake_full_pipeline(service, scenario):
        return {"watcher": {}, "diagnostician": None, "strategist": {"approved_actions": [], "pending_actions": []}}

    monkeypatch.setattr(strategist, "full_pipeline", fake_full_pipeline)
    sync_mcp()

    out = await executor.full_pipeline_with_execution("user-service", "cpu_spike")
    assert out["executor"]["incident_type"] == "cpu_spike"
    assert out["executor"]["tasks_executed"] == 0
