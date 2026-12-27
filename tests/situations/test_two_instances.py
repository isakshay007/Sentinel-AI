"""Two Sentinels on one database, as in every rollout and during a canary, and what a process leaves behind when it dies,
is stopped or loses the database (P6-T4, ADR-0012). Most of these were found by a review that reproduced them."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from agents import commander as commander_mod
from agents import locks
from agents.commander import Commander
from agents.leases import WATCHER, Away, Leases
from backend import approval, main
from backend.database import SessionLocal
from backend.models import Approval, Incident
from tests.situations.helpers import actions, approvals, incident, signal, statuses
from tests.situations.ports import BROKEN, FakeNotifier, FakeTools, fake_ports, metrics

pytestmark = pytest.mark.anyio


async def _until(true: Any) -> None:
    for _ in range(100):
        if true():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("never happened")


def _decide(incident_id: str, status: str = "approved") -> None:
    """What the API writes when a person answers."""
    [pending] = [a for a in approvals(incident_id) if a.status == "pending"]
    assert approval._decide_once(pending.id, status, "akshay", None)


def _cut_connections(url: str) -> None:
    """Every lease connection breaks, as in a restart of Postgres or a dropped idle connection."""
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = 'sentinel-leases'")


CURED = {"get_current_metrics": metrics()}  # what another process sees after the first one's fix


class Slow(FakeTools):
    """Holds the action until told to go on."""

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        super().__init__(replies)
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool == "scale_workload" and not args.get("dry_run"):
            self.reached.set()
            await self.go.wait()
        return await super().call(tool, args)


# --- leases ------------------------------------------------------------------------------------------------


async def test_one_holder_at_a_time_and_the_next_when_it_is_gone(pg_url: str) -> None:
    a, b = Leases(pg_url), Leases(pg_url)
    try:
        assert await a.take("x") and not await b.take("x")
        assert await b.take("y")  # another lease is another matter
        await a.close()  # the process ends; the server gives its locks back a moment later
        for _ in range(50):
            if await b.take("x"):
                break
            await asyncio.sleep(0.1)
        assert "x" in b.held and not await a.take("x")
        await b.drop("x")
        assert await a.take("x")
    finally:
        await a.close()
        await b.close()


async def test_a_broken_connection_costs_no_lease_unless_another_was_quicker(pg_url: str) -> None:
    a, b = Leases(pg_url), Leases(pg_url)
    try:
        assert await a.take("x") and await a.take("y")
        _cut_connections(pg_url)
        assert await a.take("x") and a.held == {"x", "y"}
        _cut_connections(pg_url)
        assert await b.take("y")
        assert await a.take("x") and a.held == {"x"}
    finally:
        await a.close()
        await b.close()


async def test_the_server_finds_out_soon_that_a_machine_is_gone(pg_url: str) -> None:
    a = Leases(pg_url)
    try:
        assert await a.take("x")
        assert await a._ask("SHOW tcp_keepalives_idle") in ("10", "0")  # 0: a socket without TCP
    finally:
        await a.close()


async def test_a_take_that_is_cancelled_leaves_no_lock_behind(pg_url: str) -> None:
    a, b = Leases(pg_url), Leases(pg_url)
    try:
        assert await a.take("warm")
        for n in range(12):
            task = asyncio.create_task(a.take(f"i{n}"))
            for _ in range(n % 6 + 1):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0.3)
        assert a.held <= {"warm"} | {f"i{n}" for n in range(12)}
        assert all([await b.take(f"i{n}") for n in range(12) if f"i{n}" not in a.held])
    finally:
        await a.close()
        await b.close()


async def test_without_a_database_nobody_can_say_who_leads() -> None:
    nobody = Leases("postgresql://nobody@127.0.0.1:1/none")
    with pytest.raises(Away):
        await nobody.take(WATCHER)


# --- who works on an incident -------------------------------------------------------------------------------


async def test_an_incident_one_instance_works_on_is_not_picked_up_by_the_other(open_commander: Any) -> None:
    tools, others = Slow(), FakeTools()
    async with open_commander(fake_ports(tools)) as a, open_commander(fake_ports(others)) as b:
        iid = await a.start(signal("cart", cpu_percent=97.0))
        work = a.spawn(a.resume(iid, {"approved": True, "by": "akshay"}))
        await tools.reached.wait()
        assert await b.recover() == [] and await a.recover() == []  # between two steps, but in good hands
        assert f"incident:{iid}" in a.leases.held
        tools.go.set()
        await work
        assert incident(iid).status == "resolved" and others.writes() == []


async def test_a_process_that_lost_the_incident_stops_before_the_next_step(open_commander: Any, pg_url: str) -> None:
    tools, others = Slow(), FakeTools(CURED)
    async with open_commander(fake_ports(tools)) as a, open_commander(fake_ports(others)) as b:
        iid = await a.start(signal("cart", cpu_percent=97.0))
        work = a.spawn(a.resume(iid, {"approved": True, "by": "akshay"}))
        await tools.reached.wait()
        _cut_connections(pg_url)
        assert await b.leases.take(f"incident:{iid}")  # quicker than a
        tools.go.set()
        await work
        assert incident(iid).status == "executing"  # a said nothing more about it
        await b.leases.drop(f"incident:{iid}")
        assert await b.recover() == [iid]
        await b.idle()
    assert others.writes() == []  # its action is on record as done: not run again
    assert incident(iid).status == "resolved"


# --- people's answers ----------------------------------------------------------------------------------------


async def test_an_approval_given_to_the_standby_is_carried_out_by_the_leader(open_commander: Any) -> None:
    """A release on trial never acts on the cluster, whoever talks to it."""
    leading, trial = FakeTools(), FakeTools()
    async with open_commander(fake_ports(leading)) as a, open_commander(fake_ports(trial)) as b:
        assert await a.leases.take(WATCHER)
        iid = await a.start(signal("cart", cpu_percent=97.0))
        _decide(iid)
        b.nudge()
        await b.idle()
        assert not b.acts and incident(iid).status == "awaiting_approval"
        assert await a.take_answers() == [iid]
        assert await a.take_answers() == []  # already on it
        await a.idle()
        assert incident(iid).status == "resolved"
        assert (leading.writes(), trial.writes()) == (["scale_workload"], [])


async def test_an_answer_that_comes_before_the_question_waits_for_it(open_commander: Any) -> None:
    class SlowSlack(FakeNotifier):
        def __init__(self) -> None:
            super().__init__()
            self.asking, self.go = asyncio.Event(), asyncio.Event()

        async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
            if kind == "approval":
                self.asking.set()
                await self.go.wait()
            return await super().post(incident_id, text, kind, **extra)

    slack = SlowSlack()
    async with open_commander(fake_ports(notifier=slack)) as a:
        work = asyncio.create_task(a.start(signal("cart", cpu_percent=97.0)))
        await slack.asking.wait()
        with SessionLocal() as db:
            iid = str(db.query(Approval).one().incident_id)
        _decide(iid)  # the console shows it already
        assert await a.take_answers() == []
        slack.go.set()
        await work
        assert await a.take_answers() == [iid]
        await a.idle()
    assert incident(iid).status == "resolved"


async def test_an_answer_outlives_the_process_and_the_connection(open_commander: Any, pg_url: str) -> None:
    async with open_commander(fake_ports()) as a:
        iid = await a.start(signal("cart", cpu_percent=97.0))
        _decide(iid)  # and a dies before it can act on it
    tools = FakeTools()
    async with open_commander(fake_ports(tools)) as b, open_commander(fake_ports(tools)) as c:
        assert await b.leases.take(WATCHER)
        _cut_connections(pg_url)
        both = await asyncio.gather(b.take_answers(), c.take_answers())
        await b.idle()
        await c.idle()
    assert [iid] in both and incident(iid).status == "resolved" and tools.writes() == ["scale_workload"]


async def test_every_expired_approval_is_told_even_after_a_restart(open_commander: Any) -> None:
    ports = fake_ports()
    async with open_commander(ports) as a:
        both = [await a.start(signal(s, cpu_percent=97.0)) for s in ("cart", "payment")]
        ports.clock.t += timedelta(hours=1)
        await commander_mod._db(commander_mod._expire_overdue, ports.clock.now(), timedelta(minutes=15))  # then a dies
    async with open_commander(ports) as b:
        assert sorted(await b.take_answers()) == sorted(both)
        await b.idle()
    assert [[x.status for x in approvals(i)] for i in both] == [["expired", "pending"]] * 2


async def test_a_decision_answers_the_escalation_it_was_made_for(open_commander: Any) -> None:
    """Ann and Bob decide within a second. Bob is told; his answer is not kept for the next question."""
    tools = Slow({"get_current_metrics": BROKEN, "scale_workload": {"error": "quota exceeded"}})
    async with open_commander(fake_ports(tools)) as a:
        assert await a.leases.take(WATCHER)
        iid = await a.start(signal("cart", cpu_percent=97.0))
        for _ in range(3):
            if incident(iid).status != "escalated":
                _decide(iid, "rejected")
                await a.take_answers()
                await a.idle()
        plans = (await a.state(iid))["plans"]
        scale = next(i for i, p in enumerate(plans) if p["actions"][0]["tool"] == "scale_workload")
        assert await a.answer(iid, {"action": "plan", "plan": scale, "by": "ann"})
        assert not await a.answer(iid, {"action": "plan", "plan": scale, "by": "bob"})
        await tools.reached.wait()
        tools.go.set()
        await a.idle()
        assert incident(iid).status == "escalated" and "answer" not in incident(iid).metadata_
        assert await a.take_answers() == [] and tools.writes() == ["scale_workload"]
        # the same decision, left over from a crash, does not fit the next question either
        commander_mod._store_answer(iid, {"action": "plan", "plan": scale, "by": "ann", "to": "escalation 1"})
        assert await a.take_answers() == []
    assert tools.writes() == ["scale_workload"]


async def test_two_writers_of_an_incidents_metadata_lose_nothing(
    open_commander: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with open_commander(fake_ports()) as a:
        iid = await a.start(signal("cart", cpu_percent=97.0))
    read, go, real = threading.Event(), threading.Event(), commander_mod.llm.today

    def slow() -> str:
        read.set()
        go.wait()
        return real()

    monkeypatch.setattr(commander_mod.llm, "today", slow)
    usage = {"calls": 1, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.1, "models": {}}
    first = asyncio.create_task(asyncio.to_thread(commander_mod._add_usage, iid, usage))
    await asyncio.to_thread(read.wait)
    second = asyncio.create_task(asyncio.to_thread(commander_mod._store_answer, iid, {"action": "resolved", "to": "x"}))
    await asyncio.sleep(0.2)
    go.set()
    await asyncio.gather(first, second)
    assert incident(iid).metadata_["answer"]["to"] == "x" and incident(iid).metadata_["llm"]["calls"] == 1


# --- what a process leaves behind ----------------------------------------------------------------------------


async def test_what_a_dead_instance_left_is_finished_once(open_commander: Any) -> None:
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
        await asyncio.gather(b.recover(), c.recover())
        await b.idle()
        await c.idle()
    # The first try is on record as begun, and nobody knows how it ended: a person looks, nothing runs again
    assert tools_b.writes() + tools_c.writes() == []
    assert statuses(iid)[-1] == "escalated" and statuses(iid).count("escalated") == 1


async def test_an_incident_without_a_checkpoint_begins_again(open_commander: Any, monkeypatch: Any) -> None:
    async with open_commander(fake_ports()) as a:
        iid = commander_mod._create_incident(signal("cart", cpu_percent=97.0))  # and the process dies
        assert await a.recover() == []  # it may still be on its way
        with SessionLocal() as db:
            db.query(Incident).update({"detected_at": datetime.now(UTC) - timedelta(minutes=2)})
            db.commit()
        assert await a.recover() == [iid]
        await a.idle()
    assert incident(iid).status == "awaiting_approval"


async def test_a_takeover_finishes_the_resolved_and_wakes_the_queued(open_commander: Any) -> None:
    class DiesAtTheNews(FakeNotifier):
        def __init__(self) -> None:
            super().__init__()
            self.at = asyncio.Event()

        async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
            if kind == "resolved":
                self.at.set()
                await asyncio.sleep(60)
            return await super().post(incident_id, text, kind, **extra)

    news = DiesAtTheNews()
    async with open_commander(fake_ports(notifier=news)) as a:
        one = await a.start(signal("cart", cpu_percent=97.0))
        two = await a.start(signal("cart", memory_percent=95.0))
        assert incident(two).status == "queued"
        a.spawn(a.resume(one, {"approved": True}))
        await news.at.wait()
    locks.acquire(["cart"], one)  # as if it had died one line earlier
    async with open_commander(fake_ports()) as b:
        assert await b.recover() == [one]
        await b.idle()
        assert not (await b.graph.aget_state(commander_mod._config(one))).next  # its postmortem is written
    assert incident(two).status != "queued"


async def test_a_step_that_breaks_is_tried_again_and_then_a_person_is_asked(
    open_commander: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commander_mod, "RETRY_AFTER_S", (0.0, 0.0, 0.0))
    tools = FakeTools()
    async with open_commander(fake_ports(tools)) as a:
        real, down = a.ports.tools.call, True

        async def call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
            if tool == "get_workload_status" and down:
                raise psycopg.OperationalError("server closed the connection")
            return await real(tool, args)

        monkeypatch.setattr(a.ports.tools, "call", call)
        iid = await a.start(signal("cart", cpu_percent=97.0))
        assert incident(iid).status == "investigating" and await a.waiting_on(iid) is None
        down = False
        assert await a.recover() == [iid]
        await a.idle()
        assert incident(iid).status == "awaiting_approval" and a._failures == {}

        down = True
        other = await a.start(signal("payment", cpu_percent=97.0))
        for _ in range(3):
            assert await a.recover() == [other]
            await a.idle()
    assert incident(other).status == "escalated"
    assert "failed 3 times in a row at the step 'investigate'" in incident(other).metadata_["escalation"]


# --- the process itself ---------------------------------------------------------------------------------------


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


async def test_a_blip_does_not_hand_the_lead_to_the_standby(
    open_commander: Any, pg_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main, "LEASE_CHECK_SECONDS", 0.05)
    async with open_commander(fake_ports()) as a, open_commander(fake_ports()) as b:
        first = asyncio.create_task(main._lead_forever(a, watch=False, shadow=False))
        await _until(lambda: a.acts)
        second = asyncio.create_task(main._lead_forever(b, watch=False, shadow=False))
        await asyncio.sleep(0.3)
        for _ in range(3):
            _cut_connections(pg_url)
            await asyncio.sleep(0.4)
            assert a.acts and not b.acts
        await main._stop(first)
        await main._stop(second)


async def test_a_release_in_the_middle_of_a_fix_sees_it_through(
    open_commander: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGTERM to the old instance: its action ends, the new one verifies. What only sleeps is dropped at once."""
    monkeypatch.setattr(main, "LEASE_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(main, "ANSWER_SECONDS", 0.05)
    tools, others = Slow(), FakeTools(CURED)
    a_ctx = open_commander(fake_ports(tools))
    a = await a_ctx.__aenter__()
    lead = asyncio.create_task(main._lead_forever(a, watch=False, shadow=False))
    await _until(lambda: a.acts)
    fixing = await a.start(signal("cart", cpu_percent=97.0))
    waiting = await a.start(signal("payment", cpu_percent=97.0))
    _decide(fixing)
    await tools.reached.wait()
    _decide(waiting, "rejected")
    await _until(lambda: len(approvals(waiting)) == 2)  # one fix under way holds nobody else up

    await main._stop(lead)
    ending = asyncio.create_task(a_ctx.__aexit__(None, None, None))
    await asyncio.sleep(0.2)
    assert not ending.done()
    tools.go.set()
    await ending
    assert actions(fixing)[0].status == "done" and incident(fixing).status == "executing"
    async with open_commander(fake_ports(others)) as b:
        assert await b.recover() == [fixing]
        await b.idle()
    assert incident(fixing).status == "resolved" and others.writes() == []
