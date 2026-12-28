"""One trace per incident (P6-T1): its steps, model and tool calls, across pauses, restarts and reopenings."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from agents import ports as P
from agents.commander import Commander
from backend import tracing
from tests.situations.helpers import signal
from tests.situations.ports import FakeModel, FakeTools, fake_ports

pytestmark = pytest.mark.anyio


class Seen:
    def __init__(self, exporter: InMemorySpanExporter) -> None:
        self.exporter = exporter

    def spans(self) -> list[ReadableSpan]:
        assert tracing._provider is not None
        tracing._provider.force_flush()
        return list(self.exporter.get_finished_spans())

    def steps(self) -> list[str]:
        return [str((s.attributes or {})["sentinel.step"]) for s in self.spans() if s.name.startswith("invoke_agent")]


@pytest.fixture
def seen() -> Iterator[Seen]:
    exporter = InMemorySpanExporter()
    assert tracing.start(exporter)
    yield Seen(exporter)
    tracing.stop()


async def test_an_incident_across_an_approval_and_a_restart_is_one_trace(open_commander: Any, seen: Seen) -> None:
    ports = fake_ports(FakeTools())
    async with open_commander(ports) as before:
        iid = await before.start(signal("cart", cpu_percent=97.0))
    assert all(s.parent is not None for s in seen.spans())  # it waits for a person: no root yet
    async with open_commander(ports) as after:
        assert await after.resume(iid, {"approved": True, "by": "akshay"})

    spans = seen.spans()
    assert {f"{s.context.trace_id:032x}" for s in spans} == {tracing.trace_id(iid)}
    [root] = [s for s in spans if s.parent is None]
    assert root.name == "incident cart" and (root.attributes or {})["sentinel.status"] == "resolved"
    assert all(s.parent.span_id == root.context.span_id for s in spans if s is not root and s.parent)
    assert root.start_time and all(root.start_time <= (s.start_time or 0) for s in spans)
    assert seen.steps() == [
        *["observe", "triage", "investigate", "plan", "policy_check", "request_approval", "await_approval"],
        *["await_approval", "execute", "verify", "resolve", "postmortem"],  # a resumed step runs again from its start
    ]


async def test_waiting_is_no_error_and_a_reopening_has_its_own_root(commander: Commander, seen: Seen) -> None:
    iid = await commander.start(signal("cart", cpu_percent=97.0))
    [waiting] = [s for s in seen.spans() if (s.attributes or {}).get("sentinel.waiting")]
    assert waiting.status.status_code is StatusCode.UNSET
    await commander.resume(iid, {"approved": True, "by": "akshay"})
    await commander.reopen(iid, signal("cart", up=0))
    runs = [(s.attributes or {})["sentinel.run"] for s in seen.spans() if s.parent is None]
    assert runs[0] == 0 and len({s.context.trace_id for s in seen.spans()}) == 1


async def test_a_step_that_breaks_says_what_broke_but_not_with_which_data(open_commander: Any, seen: Seen) -> None:
    class Broken(FakeTools):
        async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_workload_status":
                raise ValueError("customer Jane Roe said ...")
            return await super().call(tool, args)

    async with open_commander(fake_ports(Broken())) as c:
        await c.start(signal("cart", restarts=4.0))
    [bad] = [s for s in seen.spans() if s.status.status_code is StatusCode.ERROR]
    assert (bad.attributes or {})["error.type"] == "ValueError"
    assert "Jane Roe" not in bad.to_json()  # no digits: a random id may hold any of them


async def test_no_span_holds_evidence_or_prompts(open_commander: Any, seen: Seen) -> None:
    tools = FakeTools({"get_recent_errors": {"logs": [{"message": "secret-looking line", "severity": "ERROR"}]}})
    model = FakeModel([{"hypotheses": [{"cause": "it is 7", "category": "crash_loop", "confidence": 0.9}]}])
    async with open_commander(fake_ports(tools, model)) as c:
        await c.start(signal("cart", restarts=4.0))
    text = "".join(s.to_json() for s in seen.spans())
    assert "secret-looking" not in text and "it is 7" not in text


async def test_tool_calls_are_spans_below_the_step(monkeypatch: pytest.MonkeyPatch, seen: Seen) -> None:
    async def server(_server: str, tool: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"error": "no such pod cart-1"} if tool == "delete_pod" else {"up": 1}

    monkeypatch.setattr(P, "_call_mcp", server)
    iid = "5f0c1d3e-0000-4000-8000-000000000001"
    with tracing.step(iid, 0, "execute", "executor"):
        await P.McpTools().call("get_current_metrics", {"service": "cart"})
        await P.McpTools().call("delete_pod", {"service": "cart", "dry_run": True})
    read, delete, step = seen.spans()
    assert (read.name, delete.name) == ("execute_tool get_current_metrics", "execute_tool delete_pod")
    assert {s.parent.span_id for s in (read, delete) if s.parent} == {step.context.span_id}
    assert read.status.status_code is StatusCode.UNSET
    assert dict(delete.attributes or {}) | {"sentinel.tool.dry_run": True, "error.type": "tool_error"} == dict(
        delete.attributes or {}
    )
    assert "cart-1" not in delete.to_json()
