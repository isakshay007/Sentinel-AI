"""Situation 16 at the tool layer: timeouts, retries with backoff for reads only, a breaker per MCP server."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agents import ports as ports_mod
from agents.ports import Breaker, McpTools

pytestmark = pytest.mark.anyio


class Script:
    """Stands in for one MCP round trip: each call takes the next reply (an exception is raised)."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((server, tool, args))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if reply == "hang":
            await asyncio.sleep(10)
        if isinstance(reply, BaseException):
            raise reply
        return dict(reply)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    async def sleep(self, s: float) -> None:
        self.slept.append(s)

    def now(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


def tools(clock: Clock) -> McpTools:
    return McpTools(sleep=clock.sleep, monotonic=clock.now)


def install(monkeypatch: pytest.MonkeyPatch, script: Script) -> Script:
    monkeypatch.setattr(ports_mod, "_call_mcp", script)
    return script


async def test_a_read_is_retried_with_backoff(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    s = install(monkeypatch, Script(OSError("broken pipe"), OSError("broken pipe"), {"up": 1}))
    assert await tools(clock).call("get_current_metrics", {"service": "cart"}) == {"up": 1}
    assert len(s.calls) == 3 and clock.slept == [0.5, 1.0]


async def test_a_read_that_hangs_times_out(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    install(monkeypatch, Script("hang"))
    t = tools(clock)
    t.READ_TIMEOUT = 0.01
    out = await t.call("get_pod_logs", {"service": "cart"})
    assert out["error"] == "get_pod_logs timed out after 0s" and out["degraded"] == "k8s_server"


async def test_an_action_is_never_retried(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    s = install(monkeypatch, Script(OSError("connection reset"), {"status": "success"}))
    out = await tools(clock).call("restart_workload", {"service": "cart"})
    assert out == {"error": "connection reset", "tool": "restart_workload", "degraded": "k8s_server"}
    assert len(s.calls) == 1 and clock.slept == []


async def test_a_dry_run_is_retried_like_a_read(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    s = install(monkeypatch, Script(OSError("x"), {"status": "dry_run_ok"}))
    out = await tools(clock).call("restart_workload", {"service": "cart", "dry_run": True})
    assert out["status"] == "dry_run_ok" and len(s.calls) == 2


async def test_a_failing_server_opens_its_breaker_and_recovers(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    s = install(monkeypatch, Script(OSError("server crashed")))
    t = tools(clock)
    first = await t.call("get_current_metrics", {"service": "cart"})
    assert len(s.calls) == 3 and t.health() == {"telemetry_server": "open"}
    assert first["degraded"] == "telemetry_server"

    fast = await t.call("search_logs", {"query": "x"})  # same server: fails at once
    assert "circuit open" in fast["error"] and len(s.calls) == 3

    s.replies = [{"status": "ok"}]
    assert (await t.call("get_workload_status", {"service": "cart"}))["status"] == "ok"  # other servers unaffected

    clock.t += 61  # cooldown over: one trial call closes it
    assert await t.call("get_current_metrics", {"service": "cart"}) == {"status": "ok"}
    assert t.health()["telemetry_server"] == "closed"


def test_a_failed_half_open_trial_reopens() -> None:
    b = Breaker(threshold=3, cooldown=60)
    for _ in range(3):
        b.failure(0)
    assert not b.allow(30) and b.allow(60)
    b.failure(60)
    assert not b.allow(100) and b.allow(120)


async def test_unknown_tools_are_refused_without_a_call(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    s = install(monkeypatch, Script({"ok": True}))
    assert (await tools(clock).call("run_shell", {}))["error"] == "unknown tool run_shell"
    assert s.calls == []


async def test_reads_are_capped_and_an_action_does_not_wait_for_them(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """Every call is a process in the backend's pod: a cascade of incidents must not use up its memory."""
    running: list[str] = []
    most = 0
    go = asyncio.Event()

    async def slow(server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        nonlocal most
        running.append(tool)
        most = max(most, running.count("detect_anomaly"))
        if tool == "detect_anomaly":
            await go.wait()
        running.remove(tool)
        return {"ok": True}

    monkeypatch.setattr(ports_mod, "_call_mcp", slow)
    t = tools(clock)
    reads = [asyncio.create_task(t.call("detect_anomaly", {"service": "cart"})) for _ in range(20)]
    await asyncio.sleep(0)
    out = await asyncio.wait_for(t.call("restart_workload", {"service": "cart"}), 1)
    assert out == {"ok": True}
    go.set()
    assert all(r == {"ok": True} for r in await asyncio.gather(*reads))
    assert most == McpTools.READS_AT_ONCE
