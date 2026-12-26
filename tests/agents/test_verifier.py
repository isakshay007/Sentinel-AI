"""Verifier: after the window, compare the root service's metrics with what was seen at detection."""

from __future__ import annotations

import pytest

from agents import verifier
from agents.schemas import Action, Check, Plan
from tests.situations.helpers import signal
from tests.situations.ports import FakeClock, FakeTools, fake_ports, metrics

pytestmark = pytest.mark.anyio

PLAN = Plan(
    title="Scale cart",
    actions=[Action(tool="scale_workload", args={"service": "cart", "replicas": 2})],
    verification=Check(metric="cpu_percent", max_value=85.0, window_seconds=90),
)
BEFORE = signal("cart", cpu_percent=92.0)


async def check(reply: dict) -> verifier.Verification:  # type: ignore[name-defined]
    clock = FakeClock()
    v = await verifier.verify(PLAN, BEFORE, "cart", fake_ports(FakeTools({"get_current_metrics": reply}), clock=clock))
    assert clock.slept == [90]  # waited the plan's window first
    return v


async def test_recovered_when_every_threshold_is_clear() -> None:
    v = await check(metrics())
    assert v.recovered and not v.worse
    assert v.before["cpu_percent"] == 92.0 and v.after["cpu_percent"] < 85


async def test_still_breaching_is_not_recovered() -> None:
    v = await check(metrics(cpu_percent=93.0))
    assert not v.recovered and not v.worse
    assert v.reason.startswith("not recovered: cpu_percent")


async def test_another_metric_breaching_is_not_recovered_either() -> None:
    v = await check(metrics(error_rate=0.4))
    assert not v.recovered and "error_rate" in v.reason


async def test_worse_when_the_metric_grew_by_a_quarter() -> None:
    v = await check(metrics(cpu_percent=99.0))
    assert not v.worse  # 99 < 92 * 1.25
    low = signal("cart", cpu_percent=70.0, error_rate=0.2)
    out = await verifier.verify(
        PLAN, low, "cart", fake_ports(FakeTools({"get_current_metrics": metrics(cpu_percent=95.0)}))
    )
    assert out.worse and out.reason.startswith("worse:")


async def test_worse_when_the_service_went_down() -> None:
    v = await check(metrics(up=0))
    assert v.worse and "no available replica" in v.reason


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ({"error": "Prometheus timeout"}, "metrics unavailable"),
        (metrics(health_status="unknown"), "no telemetry after the fix"),
    ],
)
async def test_unknown_telemetry_is_not_recovery(reply: dict, reason: str) -> None:
    v = await check(reply)
    assert not v.recovered and v.unknown and reason in v.reason


def pod(ready: bool = True, restarts: int = 0, started: str = "2027-03-10T12:01:00+00:00", waiting: str | None = None):
    return {"ready": ready, "restarts": restarts, "started_at": started, "waiting_reason": waiting}


@pytest.mark.parametrize(
    ("pods", "recovered"),
    [
        ([pod()], True),  # new pod after a restart: the counter only remembers the OOM kill before the fix
        ([pod(restarts=2, started="2027-03-10T11:00:00+00:00"), pod()], True),  # old pod's restarts predate it
        ([pod(restarts=1)], False),  # restarted again since the fix
        ([pod(ready=False)], False),
        ([pod(waiting="CrashLoopBackOff")], False),
        ([], False),
    ],
)
async def test_a_lagging_restart_counter_defers_to_the_pods(pods: list, recovered: bool) -> None:
    replies = {"get_current_metrics": metrics(restarts=1.0), "get_workload_status": {"pods": pods}}
    plan = PLAN.model_copy(update={"verification": Check(metric="restarts", max_value=0.5, window_seconds=120)})
    v = await verifier.verify(plan, signal("cart", restarts=3.0), "cart", fake_ports(FakeTools(replies)))
    assert v.recovered is recovered


async def test_the_verifier_reads_only_the_minutes_since_the_fix() -> None:
    tools = FakeTools({"get_current_metrics": metrics()})
    plan = PLAN.model_copy(update={"verification": Check(metric="error_rate", max_value=0.1, window_seconds=180)})
    await verifier.verify(plan, BEFORE, "cart", fake_ports(tools))
    assert tools.called("get_current_metrics") == [{"service": "cart", "window_minutes": 2}]


async def test_a_fix_that_seems_to_have_failed_is_looked_at_once_more() -> None:
    """The outage's last minutes arrive late: 14% errors three minutes after a rollback that worked."""
    clock = FakeClock()
    tools = FakeTools({"get_current_metrics": [metrics(error_rate=0.14), metrics()]})
    v = await verifier.verify(PLAN, BEFORE, "cart", fake_ports(tools, clock=clock), recheck_seconds=60)
    assert v.recovered and clock.slept == [90, 60]


@pytest.mark.parametrize(("points", "recovered"), [(28, False), (3, True)])
async def test_silence_is_recovery_only_for_a_service_that_was_silent_before(points: int, recovered: bool) -> None:
    clock = FakeClock()
    silent = metrics(response_time_ms=0.0, health_status="healthy")
    tools = FakeTools({"get_current_metrics": silent, "get_metric_history": {"data_points": points}})
    v = await verifier.verify(PLAN, BEFORE, "cart", fake_ports(tools, clock=clock))
    assert v.recovered is recovered
    if not recovered:
        assert "answered no request" in v.reason and sum(clock.slept) == verifier.SILENT_AFTER


@pytest.mark.parametrize(
    ("before", "after", "recovered"),
    [
        (0.07, 0.076, False),  # never over the fixed 10%: being under it proves nothing
        (0.07, 0.01, True),
        (0.30, 0.05, True),  # was over the fixed limit, and is well under it now
    ],
)
async def test_a_mild_fault_must_fall_below_the_level_that_raised_the_alert(
    before: float, after: float, recovered: bool
) -> None:
    mild = signal("cart", error_rate=before)
    mild.anomalies[0]["threshold"] = 0.03
    tools = FakeTools({"get_current_metrics": metrics(error_rate=after)})
    v = await verifier.verify(PLAN, mild, "cart", fake_ports(tools))
    assert v.recovered is recovered
    if not recovered:
        assert "the level that raised the alert" in v.reason


async def test_memory_at_the_level_a_service_rests_at_is_recovery() -> None:
    """``email`` rests at 70% of its limit; the alert came at 60%, for the growth."""
    leak = signal("email", memory_percent=76.0)
    leak.anomalies[0]["threshold"] = 60.0
    tools = FakeTools({"get_current_metrics": metrics(memory_percent=70.0)})
    assert (await verifier.verify(PLAN, leak, "email", fake_ports(tools))).recovered
