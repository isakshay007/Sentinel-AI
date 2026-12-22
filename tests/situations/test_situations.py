"""One end-to-end test per situation in docs/v2/ARCHITECTURE.md ("Every situation and its flow").

Each test starts an incident through the Incident Commander and checks where it ends, the path it took and
what it changed in the (fake) cluster.
"""

from __future__ import annotations

from typing import Any

import pytest

from agents.commander import Commander
from tests.situations.helpers import actions, approvals, incident, signal, statuses
from tests.situations.ports import FakeTools, fake_ports, metrics

pytestmark = pytest.mark.anyio

FIXED = ["detected", "triaged", "investigating", "diagnosed", "planned", "policy_check", "executing", "verifying"]


class Crash(BaseException):
    """The process dies: not an error the Commander handles."""


# 1 ─ known fault, safe fix ───────────────────────────────────────────────────────────────────────────────


async def test_1_safe_fix_runs_without_approval_and_resolves(commander: Commander, tools: FakeTools) -> None:
    tools.replies["get_workload_status"] = {"replicas": {"desired": 2, "available": 1}}
    iid = await commander.start(signal("cart", restarts=4.0))

    assert incident(iid).status == "resolved"
    assert statuses(iid) == [*FIXED, "resolved"]
    assert tools.writes() == ["delete_pod"]
    assert approvals(iid) == []


# 2 ─ risky fix waits for approval ──────────────────────────────────────────────────────────────────────────


async def test_2_risky_fix_waits_for_approval_then_resolves(commander: Commander, tools: FakeTools) -> None:
    iid = await commander.start(signal("cart", cpu_percent=97.0))

    assert incident(iid).status == "awaiting_approval"
    assert tools.writes() == []
    [approval] = approvals(iid)
    assert approval.tool == "scale_workload" and approval.risk_level == "risky"
    assert await commander.waiting_on(iid) == {"type": "approval", "approval_id": approval.id}

    assert await commander.resume(iid, {"approved": True, "by": "akshay"})
    assert incident(iid).status == "resolved"
    assert tools.called("scale_workload") == [
        {"service": "cart", "replicas": 2, "reason": tools.called("scale_workload")[0]["reason"]}
    ]


# 9 ─ two incidents on the same service ─────────────────────────────────────────────────────────────────────


async def test_9_second_incident_waits_for_the_service_lock(commander: Commander, tools: FakeTools) -> None:
    first = await commander.start(signal("cart", cpu_percent=97.0))  # holds the lock while awaiting approval
    second = await commander.start(signal("cart", memory_percent=95.0))

    assert incident(second).status == "queued"
    assert await commander.waiting_on(second) == {"type": "lock", "service": "cart"}

    await commander.resume(first, {"approved": True})
    await commander.idle()

    assert incident(first).status == "resolved"
    # woken when the first released the lock: its restart is risky, so it now waits for its own approval
    assert incident(second).status == "awaiting_approval"
    assert statuses(second)[-3:] == ["queued", "policy_check", "awaiting_approval"]


# 15 ─ crash mid-incident ───────────────────────────────────────────────────────────────────────────────────


async def test_15_crash_after_the_action_resumes_without_repeating_it(open_commander: Any) -> None:
    tools = FakeTools({"get_workload_status": {"replicas": {"desired": 2}}})
    tools.replies["get_current_metrics"] = [Crash(), metrics()]  # dies while verifying
    ports = fake_ports(tools)
    async with open_commander(ports) as c:
        with pytest.raises(Crash):
            await c.start(signal("cart", restarts=4.0))
    [iid] = [a.incident_id for a in actions_all(tools)]  # the incident that ran the action
    assert incident(iid).status == "verifying"

    async with open_commander(ports) as restarted:
        assert await restarted.recover() == [iid]
        await restarted.idle()

    assert incident(iid).status == "resolved"
    assert tools.writes() == ["delete_pod"]  # once


async def test_15_crash_during_the_action_never_runs_it_twice(open_commander: Any) -> None:
    tools = FakeTools({"get_workload_status": {"replicas": {"desired": 2}}, "delete_pod": Crash()})
    ports = fake_ports(tools)
    async with open_commander(ports) as c:
        with pytest.raises(Crash):
            await c.start(signal("cart", restarts=4.0))
    [row] = actions_all(tools)
    assert row.status == "started"  # claimed, never finished

    tools.replies["delete_pod"] = {"status": "completed"}
    async with open_commander(ports) as restarted:
        await restarted.recover()
        await restarted.idle()

    assert tools.writes() == ["delete_pod"]  # the crashed call only; not run again
    assert incident(row.incident_id).status == "escalated"  # its outcome is unknown: a human checks


def actions_all(tools: FakeTools) -> list[Any]:
    from backend.database import SessionLocal
    from backend.models import ExecutedAction

    db = SessionLocal()
    try:
        rows = db.query(ExecutedAction).all()
        for r in rows:
            db.expunge(r)
        return rows
    finally:
        db.close()


__all__ = ["actions"]
