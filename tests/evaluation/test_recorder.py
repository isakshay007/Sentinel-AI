"""The recorder against a fake cluster on a virtual clock: what it keeps, when it throws a run away, and that it
never leaves a fault behind."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from backend.telemetry import SERVICES
from evaluation import recorder as R
from evaluation.scenarios import ADDRESSES, BY_ID, MEMORY_MI
from faults import runner

pytestmark = pytest.mark.anyio
T0 = datetime(2027, 1, 1, tzinfo=UTC)


class VirtualClock(R.Clock):
    """Time moves only when every task sleeps: the earliest sleeper wakes."""

    def __init__(self) -> None:
        self.t = T0
        self.waiting: list[tuple[datetime, int, asyncio.Event]] = []
        self.n = 0

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.n += 1
        event = asyncio.Event()
        entry = (self.t + timedelta(seconds=seconds), self.n, event)
        self.waiting.append(entry)
        try:
            await event.wait()
        finally:
            if entry in self.waiting:
                self.waiting.remove(entry)

    async def drive(self) -> None:
        while True:
            await asyncio.sleep(0.002)  # real time for to_thread calls to come back
            if self.waiting:
                first = min(self.waiting, key=lambda e: e[:2])
                self.waiting.remove(first)
                self.t = max(self.t, first[0])
                first[2].set()


def deployment(name: str) -> dict[str, Any]:
    limit = f"{MEMORY_MI[name][0]}Mi" if name in MEMORY_MI else "64Mi"
    env = [{"name": k, "value": v} for k, v in ADDRESSES.get(name, {}).items()]
    container = {"name": name, "env": env, "resources": {"limits": {"memory": limit}}}
    return {
        "metadata": {"name": name},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [container]}}},
        "status": {"availableReplicas": 1},
    }


class Cluster:
    """Just enough kubectl: one experiment at a time, nodes, pods and Deployments."""

    def __init__(self) -> None:
        self.active: list[str] = []
        self.log: list[str] = []
        self.node = "node-1"
        self.injects = True
        self.deployments = {s: deployment(s) for s in SERVICES}

    def __call__(self, args: Sequence[str], stdin: str | None) -> str:
        a = list(args)[3:]  # kubectl -n otel-demo
        self.log.append(" ".join(a[:3]))
        if a[0] == "apply":
            self.active.append(json.loads(stdin or "{}")["metadata"]["name"])
        elif a[:2] == ["delete", "podchaos,networkchaos,stresschaos"]:
            self.active.clear()
        elif a[0] == "delete":
            self.active.remove(json.loads(stdin or "{}")["metadata"]["name"])
        elif a[:2] == ["get", "nodes"]:
            return json.dumps({"items": [{"metadata": {"uid": self.node}}]})
        elif a[:2] == ["get", "pods"]:
            status = {"containerStatuses": [{"restartCount": 0}]}
            return json.dumps({"items": [{"metadata": {"name": "flagd-1"}, "status": status}]})
        elif a[:2] == ["get", "deployments"]:
            return json.dumps({"items": list(self.deployments.values())})
        elif a[:2] == ["get", "configmap"]:
            return json.dumps({"flags": {"adFailure": {"defaultVariant": "off", "variants": {}}}})
        elif a[:2] == ["set", "env"]:
            container = self.deployments[a[2].split("/")[1]]["spec"]["template"]["spec"]["containers"][0]
            values = dict(v.split("=", 1) for v in a[3:])
            container["env"] = [{**e, "value": values.get(e["name"], e["value"])} for e in container["env"]]
        elif a[0] == "get" and "chaos" in a[1] and a[-1] == "json":
            held = "True" if self.injects else "False"
            conditions = [{"type": t, "status": held} for t in ("Selected", "AllInjected")]
            return json.dumps({"status": {"conditions": conditions}})
        return ""


class FakeSource:
    def __init__(self, clock: VirtualClock, cluster: Cluster) -> None:
        self.clock, self.cluster = clock, cluster
        self.silent_after: datetime | None = None

    async def kube(self, tool: str, service: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": tool, "service": service, "faulty": bool(self.cluster.active)}

    async def rows(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if self.silent_after and self.clock.now() > self.silent_after:
            raise RuntimeError("HTTP 503")
        ts = self.clock.now().replace(second=0, microsecond=0)
        slow = 900.0 if self.cluster.active else 5.0
        return [{"ts": ts, "service": s, "up": 1.0, "response_time_ms": slow} for s in SERVICES]

    async def windows(self, start: datetime, end: datetime, minutes: int) -> list[dict[str, Any]]:
        return [{"ts": start.isoformat(), "service": "cart", "error_rate": 0.0}]

    async def logs(self, service: str, start: datetime, end: datetime) -> tuple[list[dict[str, Any]], bool]:
        return [{"timestamp": start.isoformat(), "message": "hello", "level": "INFO"}], service == "ad"

    async def graph(self) -> dict[str, Any]:
        return {"source": "traces", "graph": {"frontend": ["cart"]}}


class Rig:
    def __init__(self, tmp: Path) -> None:
        self.cluster, self.clock = Cluster(), VirtualClock()
        self.source = FakeSource(self.clock, self.cluster)
        self.store = R.Store(tmp)
        kubectl = runner.Kubectl("", run=self.cluster, sleep=lambda _: None)
        self.recorder = R.Recorder(kubectl, self.store, self.source, self.clock, journalled=False)

    async def do(self, coro: Any) -> Any:
        driver = asyncio.create_task(self.clock.drive())
        try:
            return await asyncio.wait_for(coro, 60)
        finally:
            driver.cancel()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


SLOW = BY_ID["delay-cart-300ms"]


async def test_a_recording_holds_what_the_tools_would_have_said(rig: Rig, tmp_path: Path) -> None:
    out = await rig.do(rig.recorder.run([SLOW]))
    assert out == {"recorded": [SLOW.id], "failed": [], "left": []}
    rec = R.load(tmp_path / f"{SLOW.id}.json.gz")
    times = {k: datetime.fromisoformat(v) for k, v in rec["times"].items()}
    assert (times["recover"] - times["injected"]).total_seconds() == R.FAULT_S
    assert (times["ended"] - times["recovered"]).total_seconds() == R.RECOVERY_S
    # Unchanged answers are kept once: before, during and after the fault
    status = [k for k in rec["kube"] if k["tool"] == "get_workload_status" and k["service"] == "cart"]
    assert [k["answer"]["faulty"] for k in status] == [False, True, False]
    seen = datetime.fromisoformat(status[1]["seen"])
    assert timedelta(0) <= seen - times["inject"] <= timedelta(seconds=R.KUBE_EVERY_S)
    slow = [r for r in rec["rows"] if r["service"] == "cart" and r["response_time_ms"] == 900.0]
    assert slow and all(r["seen"] >= r["ts"] for r in slow)
    assert set(rec["windows"]) == {str(w) for w in R.WINDOWS}
    assert rec["logs_cut"] == ["ad"] and set(rec["logs"]) == set(SERVICES)
    assert rig.cluster.active == []


async def test_cut_logs_are_read_again_later(rig: Rig, tmp_path: Path) -> None:
    await rig.do(rig.recorder.run([SLOW]))
    asked: list[tuple[str, datetime]] = []

    async def longer(service: str, start: datetime, end: datetime) -> tuple[list[dict[str, Any]], bool]:
        asked.append((service, start))
        return [{"message": "one"}, {"message": "two"}], False

    rig.source.logs = longer  # type: ignore[method-assign]
    assert await R.refill(rig.store, rig.source) == [SLOW.id]
    rec = R.load(tmp_path / f"{SLOW.id}.json.gz")
    assert rec["logs_cut"] == [] and len(rec["logs"]["ad"]) == 2 and len(rec["logs"]["cart"]) == 1
    assert asked == [("ad", datetime.fromisoformat(rec["times"]["started"]) - R.HISTORY)]
    assert await R.refill(rig.store, rig.source) == []


async def test_windows_with_a_value_a_minute_are_read_again(rig: Rig, tmp_path: Path) -> None:
    await rig.do(rig.recorder.run([SLOW]))
    rec = R.load(tmp_path / f"{SLOW.id}.json.gz")
    assert rec["window_step_s"] == R.WINDOW_STEP_S
    del rec["window_step_s"]  # as the first recordings were
    await rig.store.save({**rec, "windows": {}})
    assert await R.refill(rig.store, rig.source) == [SLOW.id]
    assert set(R.load(tmp_path / f"{SLOW.id}.json.gz")["windows"]) == {str(w) for w in R.WINDOWS}


async def test_what_is_recorded_is_not_recorded_again(rig: Rig) -> None:
    await rig.do(rig.recorder.run([SLOW]))
    before = len(rig.cluster.log)
    assert (await rig.do(rig.recorder.run([SLOW])))["recorded"] == []
    assert len(rig.cluster.log) == before


async def test_a_quiet_scenario_injects_nothing(rig: Rig) -> None:
    assert (await rig.do(rig.recorder.run([BY_ID["healthy-1"]])))["recorded"] == ["healthy-1"]
    assert not any(line.startswith("apply") for line in rig.cluster.log)


async def test_a_run_through_a_preemption_is_done_again(rig: Rig) -> None:
    original = rig.source.graph

    async def preempted() -> dict[str, Any]:
        rig.cluster.node = "node-2"  # stays: the second run starts and ends on it
        return await original()

    rig.source.graph = preempted  # type: ignore[method-assign]
    out = await rig.do(rig.recorder.run([SLOW]))
    assert out["recorded"] == [SLOW.id]
    assert sum(line.startswith("apply") for line in rig.cluster.log) == 2


async def test_a_fault_that_never_took_hold_is_not_a_recording(rig: Rig) -> None:
    rig.cluster.injects = False
    out = await rig.do(rig.recorder.run([SLOW]))
    assert out["failed"] == [SLOW.id] and rig.cluster.active == []
    assert await rig.store.done() == set()


async def test_a_gap_in_the_samples_is_not_a_recording(rig: Rig) -> None:
    rig.source.silent_after = T0 + timedelta(minutes=6)
    with pytest.raises(R.Invalid, match="no sample"):
        await rig.do(rig.recorder.record(SLOW))
    assert rig.cluster.active == []


async def test_a_broken_cluster_stops_the_recorder(rig: Rig) -> None:
    rig.cluster.injects = False
    three = [BY_ID[i] for i in ("delay-cart-300ms", "delay-ad-1000ms", "delay-quote-1000ms")]
    with pytest.raises(RuntimeError, match="in a row"):
        await rig.do(rig.recorder.run(three))


async def test_a_killed_recorder_recovers_the_fault(rig: Rig) -> None:
    async def kill() -> None:
        task = asyncio.create_task(rig.recorder.record(SLOW))
        while not rig.cluster.active:  # noqa: ASYNC110 - the fake has no event to wait on
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    await rig.do(kill())
    assert rig.cluster.active == []


async def test_it_starts_nothing_it_could_not_finish(rig: Rig) -> None:
    out = await rig.do(rig.recorder.run([SLOW], until=T0 + timedelta(minutes=5)))
    assert out == {"recorded": [], "failed": [], "left": [SLOW.id]}


async def test_a_clean_start_puts_a_bad_rollout_back(rig: Rig) -> None:
    """The recorder was killed without a chance to recover (its node was preempted)."""
    env = rig.cluster.deployments["checkout"]["spec"]["template"]["spec"]["containers"][0]["env"]
    next(e for e in env if e["name"] == "PAYMENT_ADDR")["value"] = "payment:9999"
    rig.cluster.active.append("left-over")
    await rig.do(rig.recorder.clean())
    assert rig.cluster.active == []
    assert R.drift({"items": list(rig.cluster.deployments.values())}) == {}


async def test_a_chart_the_scenarios_do_not_match_stops_the_recorder(rig: Rig) -> None:
    limits = rig.cluster.deployments["cart"]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
    limits["memory"] = "999Mi"  # `set resources` is a no-op in the fake: recovering does not help
    with pytest.raises(RuntimeError, match="cart"):
        await rig.do(rig.recorder.clean())


def test_unwell_looks_at_the_newest_minute_only() -> None:
    rows = [
        {"service": "cart", "ts": "2027-01-01T00:01:00", "up": 1.0, "response_time_ms": 900.0},
        {"service": "cart", "ts": "2027-01-01T00:02:00", "up": 1.0, "response_time_ms": 5.0},
        {"service": "ad", "ts": "2027-01-01T00:02:00", "up": 0.0},
    ]
    assert R.unwell(rows) == ["ad"]


def test_every_recorded_tool_is_a_real_read_only_tool() -> None:
    from agents import tools
    from mcp_servers import k8s_server

    for tool, _ in R.KUBE_CALLS:
        assert tools.tier(tool) == tools.SAFE and tool not in tools.ACTIONS
        assert callable(getattr(k8s_server, tool))
