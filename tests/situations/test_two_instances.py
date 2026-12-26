"""Two Sentinels on one database, as in every rollout and during a canary (P6-T4)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agents.commander import Commander
from agents.leases import WATCHER, Leases
from backend import main
from tests.situations.helpers import approvals, incident, signal
from tests.situations.ports import FakeTools, fake_ports

pytestmark = pytest.mark.anyio


async def _until(true: Any) -> None:
    for _ in range(100):
        if true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("never happened")


async def test_one_holder_at_a_time_and_the_next_when_its_connection_dies(pg_url: str) -> None:
    a, b = Leases(pg_url), Leases(pg_url)
    try:
        assert await a.take("x") and not await b.take("x")
        assert await a.take("x")  # still
        assert await b.take("y")  # another lease is another matter
        assert a._conn is not None
        await a._conn.close()  # the process died, or its network did
        assert await b.take("x")
        assert not await a.take("x")  # and a finds out when it asks
        await b.drop("x")
        assert await a.take("x")
    finally:
        await a.close()
        await b.close()


async def test_without_a_database_nobody_leads() -> None:
    nobody = Leases("postgresql://nobody@127.0.0.1:1/none")
    assert not await nobody.take(WATCHER)


class Slow(FakeTools):
    """Holds the action until told to go on."""

    def __init__(self) -> None:
        super().__init__()
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "scale_workload" and not args.get("dry_run"):
            self.reached.set()
            await self.go.wait()
        return await super().call(tool, args)


async def test_an_incident_one_instance_works_on_is_not_picked_up_by_the_other(open_commander: Any) -> None:
    tools, others = Slow(), FakeTools()
    async with open_commander(fake_ports(tools)) as a, open_commander(fake_ports(others)) as b:
        iid = await a.start(signal("cart", cpu_percent=97.0))
        work = a.spawn(a.resume(iid, {"approved": True, "by": "akshay"}))
        await tools.reached.wait()
        assert await b.recover() == []  # between two nodes, but in good hands
        tools.go.set()
        await work
        assert incident(iid).status == "resolved" and others.writes() == []


async def test_an_approval_given_to_the_standby_is_carried_out_by_the_leader(open_commander: Any) -> None:
    """A release on trial never acts on the cluster, whoever talks to it."""
    leading, trial = FakeTools(), FakeTools()
    async with open_commander(fake_ports(leading)) as a, open_commander(fake_ports(trial)) as b:
        assert a.leases and await a.leases.take(WATCHER)
        iid = await a.start(signal("cart", cpu_percent=97.0))
        [approval] = approvals(iid)
        await b.answer(iid, {"approved": True, "by": "akshay", "approval_id": approval.id})
        await b.idle()
        assert not b.acts and incident(iid).status == "awaiting_approval"
        assert await a.take_answers() == [iid]
        assert incident(iid).status == "resolved" and "answer" not in incident(iid).metadata_
        assert (leading.writes(), trial.writes()) == (["scale_workload"], [])


async def test_an_answer_outlives_the_process_it_was_given_to_and_counts_once(open_commander: Any) -> None:
    tools = FakeTools()
    async with open_commander(fake_ports(tools)) as a:
        iid = await a.start(signal("cart", cpu_percent=97.0))
        [approval] = approvals(iid)
        await a.answer(iid, {"approved": True, "by": "akshay", "approval_id": "an older question"})
        assert await a.take_answers() == []  # and it is not kept for the next one
        await a.answer(iid, {"approved": True, "by": "akshay", "approval_id": approval.id})  # then a dies
    async with open_commander(fake_ports(tools)) as b:
        both = await asyncio.gather(b.take_answers(), b.take_answers())
        await b.idle()
    assert sorted(map(len, both)) == [0, 1]
    assert incident(iid).status == "resolved" and tools.writes() == ["scale_workload"]


async def test_what_a_dead_instance_left_is_picked_up_once(open_commander: Any) -> None:
    dying, tools_b, tools_c = Slow(), FakeTools(), FakeTools()
    async with open_commander(fake_ports(tools_b)) as b, open_commander(fake_ports(tools_c)) as c:
        a_ctx = open_commander(fake_ports(dying))
        a: Commander = await a_ctx.__aenter__()
        iid = await a.start(signal("cart", cpu_percent=97.0))
        work = a.spawn(a.resume(iid, {"approved": True, "by": "akshay"}))
        await dying.reached.wait()
        work.cancel()  # killed in the middle of the action
        await a.idle()
        await a_ctx.__aexit__(None, None, None)
        taken = await asyncio.gather(b.recover(), c.recover())
        await b.idle()
        await c.idle()
        assert sum(map(len, taken)) >= 1
    # The first try is on record as started, so it counts as done or failed, never as "do it again"
    assert len(tools_b.writes()) + len(tools_c.writes()) <= 1
    assert incident(iid).status in ("resolved", "escalated")


async def test_only_the_leader_acts_and_the_standby_takes_over(
    open_commander: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[tuple[str, bool]] = []
    names: dict[int, str] = {}

    async def watcher(commander: Commander, standby: bool = False) -> None:
        while True:
            polls.append((names[id(commander)], standby))
            await asyncio.sleep(0.02)

    monkeypatch.setattr("agents.watcher_loop.watcher_loop", watcher)
    monkeypatch.setattr(main, "LEASE_CHECK_SECONDS", 0.05)
    async with open_commander(fake_ports()) as a, open_commander(fake_ports()) as b:
        names |= {id(a): "a", id(b): "b"}
        first = asyncio.create_task(main._lead_forever(a, watch=True, shadow=False))
        await _until(lambda: ("a", False) in polls)
        second = asyncio.create_task(main._lead_forever(b, watch=True, shadow=False))
        await _until(lambda: ("b", True) in polls)
        assert ("b", False) not in polls
        await main._stop(first)  # a rollout ends the old instance
        await _until(lambda: ("b", False) in polls)
        assert ("a", True) not in polls
        await main._stop(second)
