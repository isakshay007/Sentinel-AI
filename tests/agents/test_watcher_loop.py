"""Watcher loop: turns liveness and telemetry into signals for the Commander, deduplicates and reopens.

Telemetry, the Kubernetes API and the Commander are replaced; incidents live in the test database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agents import watcher_loop
from agents.policy import Policy
from agents.schemas import Signal
from backend.database import SessionLocal
from backend.models import Incident

pytestmark = pytest.mark.anyio

SVC = "cart"


class FakeCommander:
    policy = Policy()

    def __init__(self) -> None:
        self.started: list[Signal] = []
        self.reopened: list[tuple[str, Signal]] = []
        self.tasks: list[Any] = []

    async def start(self, signal: Signal) -> str:
        self.started.append(signal)
        return "new"

    async def reopen(self, incident_id: str, signal: Signal) -> None:
        self.reopened.append((incident_id, signal))

    def spawn(self, coro: Any) -> None:
        self.tasks.append(coro)

    async def drain(self) -> None:
        while self.tasks:
            await self.tasks.pop(0)


def health(service: str, status: str = "healthy") -> dict[str, Any]:
    return {"service": service, "status": status, "up": None if status == "unknown" else 1}


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Every service healthy and running; tests change ``world``."""
    world: dict[str, Any] = {"down": set(), "anomalies": {}, "unknown": set(), "replicas": 1}
    watcher_loop._first_bad.clear()
    for d in (watcher_loop._anomaly_streak, watcher_loop._missing_streak):
        d.clear()
    watcher_loop._starting.clear()

    async def all_health() -> list[dict[str, Any]]:
        return [health(s, "unknown" if s in world["unknown"] else "healthy") for s in watcher_loop.SERVICES]

    async def anomalies(service: str) -> dict[str, Any] | None:
        return world["anomalies"].get(service)

    async def replicas(service: str) -> tuple[int, int]:
        return (0, 1) if service in world["down"] else (world["replicas"], 1)

    monkeypatch.setattr(watcher_loop, "get_all_services_health", all_health)
    monkeypatch.setattr(watcher_loop, "check_anomalies", anomalies)
    monkeypatch.setattr(watcher_loop, "_replicas", replicas)
    return world


def anomaly(service: str = SVC, metric: str = "memory_percent", value: float = 95.0) -> dict[str, Any]:
    return {
        "service": service,
        "anomalies": [{"metric": metric, "value": value, "threshold": 85.0, "severity": "critical"}],
        "worst_severity": "critical",
        "detection_metrics": {metric: value, "up": 1},
    }


def add_incident(status: str, service: str = SVC, resolved_minutes_ago: float | None = None) -> str:
    db = SessionLocal()
    try:
        inc = Incident(title="x", status=status, metadata_={"service": service})
        if resolved_minutes_ago is not None:
            inc.resolved_at = (datetime.now(UTC) - timedelta(minutes=resolved_minutes_ago)).replace(tzinfo=None)
        db.add(inc)
        db.commit()
        return inc.id
    finally:
        db.close()


async def test_anomaly_needs_consecutive_polls(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["anomalies"][SVC] = anomaly()
    assert await watcher_loop.poll(c) == []  # type: ignore[arg-type]
    [sig] = await watcher_loop.poll(c)  # type: ignore[arg-type]
    await c.drain()
    assert sig.service == SVC and sig.source == "metrics" and sig.severity == "critical"
    assert [s.service for s in c.started] == [SVC]
    assert sig.metrics["memory_percent"] == 95.0


async def test_healthy_poll_resets_the_streak(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["anomalies"][SVC] = anomaly()
    await watcher_loop.poll(c)  # type: ignore[arg-type]
    quiet["anomalies"].clear()
    await watcher_loop.poll(c)  # type: ignore[arg-type]
    quiet["anomalies"][SVC] = anomaly()
    assert await watcher_loop.poll(c) == []  # type: ignore[arg-type]


async def test_down_service_signals_at_once_but_not_in_grace(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["down"].add(SVC)
    assert await watcher_loop.poll(c, in_grace=True) == []  # type: ignore[arg-type]
    [sig] = await watcher_loop.poll(c)  # type: ignore[arg-type]
    await c.drain()
    assert sig.source == "liveness" and sig.anomalies[0]["metric"] == "up"


async def test_signals_in_one_poll_list_each_other(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["down"].update({"cart", "checkout"})
    sigs = await watcher_loop.poll(c)  # type: ignore[arg-type]
    await c.drain()
    by = {s.service: s for s in sigs}
    assert by["cart"].related == ["checkout"] and by["checkout"].related == ["cart"]


async def test_missing_telemetry_from_a_running_service(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["unknown"].add(SVC)
    for _ in range(watcher_loop.MISSING_THRESHOLD - 1):
        assert await watcher_loop.poll(c) == []  # type: ignore[arg-type]
    [sig] = await watcher_loop.poll(c)  # type: ignore[arg-type]
    await c.drain()
    assert sig.source == "missing_telemetry" and "no metrics" in sig.summary
    assert c.started[0].source == "missing_telemetry"


async def test_no_telemetry_from_a_scaled_down_service_is_not_an_incident(db: None, quiet: dict[str, Any]) -> None:
    c = FakeCommander()
    quiet["unknown"].add(SVC)
    quiet["replicas"] = 0
    quiet["down"].clear()

    async def scaled_to_zero(service: str) -> tuple[int, int]:
        return (0, 0)

    watcher_loop._replicas = scaled_to_zero  # type: ignore[assignment]  # restored by monkeypatch teardown
    for _ in range(watcher_loop.MISSING_THRESHOLD + 1):
        sigs = await watcher_loop.poll(c)  # type: ignore[arg-type]
    assert sigs == []


async def test_active_incident_suppresses_a_second(db: None) -> None:
    c = FakeCommander()
    add_incident("awaiting_approval")
    assert await watcher_loop.hand_over(c, Signal(service=SVC)) is None  # type: ignore[arg-type]
    assert c.started == []


async def test_recent_resolution_reopens(db: None) -> None:
    c = FakeCommander()
    iid = add_incident("resolved", resolved_minutes_ago=5)
    assert await watcher_loop.hand_over(c, Signal(service=SVC)) == iid  # type: ignore[arg-type]
    assert c.reopened[0][0] == iid and c.started == []


async def test_old_resolution_opens_a_new_incident(db: None) -> None:
    c = FakeCommander()
    add_incident("resolved", resolved_minutes_ago=45)
    assert await watcher_loop.hand_over(c, Signal(service=SVC)) == "new"  # type: ignore[arg-type]


def test_to_signal_marks_warning_as_high() -> None:
    sig = watcher_loop.to_signal({**anomaly(), "worst_severity": "warning"}, [SVC, "ad"])
    assert sig.severity == "high" and sig.related == ["ad"] and sig.summary == "memory_percent=95.0"


def add_grouped(service: str, parent: str) -> str:
    with SessionLocal() as db:
        inc = Incident(title="x", status="grouped", metadata_={"service": service, "parent_incident_id": parent})
        db.add(inc)
        db.commit()
        return inc.id


def test_a_symptom_grouped_under_an_open_cascade_is_covered(db: None) -> None:
    """Live run (P3): every poll opened another grouped incident for frontend while its upstream was open."""
    parent = add_incident("awaiting_approval", service="cart")
    add_grouped("frontend", parent)
    assert watcher_loop.get_open_incident_for_service("frontend").id == parent  # type: ignore[union-attr]


def test_a_grouping_whose_parent_is_closed_covers_nothing(db: None) -> None:
    parent = add_incident("resolved", service="cart")
    add_grouped("frontend", parent)
    assert watcher_loop.get_open_incident_for_service("frontend") is None


@pytest.mark.parametrize(
    ("metric", "threshold", "last_minutes", "raised"),
    [
        ("response_time_ms", 40.0, {"response_time_ms": 12.0}, False),  # the outage is over; five minutes still hold it
        ("response_time_ms", 40.0, {"response_time_ms": 900.0}, True),
        ("response_time_ms", 40.0, {"response_time_ms": 0.0}, True),  # nothing answered: it may hang
        ("error_rate", 0.05, {"response_time_ms": 12.0, "error_rate": 0.0}, False),
        ("restarts", 0.5, {"response_time_ms": 0.0, "restarts": 0.0}, False),
        ("memory_percent", 85.0, {}, True),  # does not look back
        ("error_rate", 0.05, None, True),  # the read failed
    ],
)
async def test_an_anomaly_must_still_show_in_the_last_minutes(
    quiet: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    metric: str,
    threshold: float,
    last_minutes: dict[str, float] | None,
    raised: bool,
) -> None:
    async def recent(service: str, window_minutes: int) -> dict[str, Any]:
        assert (service, window_minutes) == (SVC, watcher_loop.RECENT_MINUTES)
        if last_minutes is None:
            raise RuntimeError("429")
        return last_minutes

    monkeypatch.setattr(watcher_loop, "get_service_health", recent)
    found = {**anomaly(metric=metric, value=1000.0)}
    found["anomalies"][0]["threshold"] = threshold
    quiet["anomalies"][SVC] = found
    c = FakeCommander()
    await watcher_loop.poll(c)  # type: ignore[arg-type]
    assert bool(await watcher_loop.poll(c)) is raised  # type: ignore[arg-type]


async def test_detection_is_timed_from_the_first_bad_minute(
    db: None, quiet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    timed: list[Any] = []
    monkeypatch.setattr(watcher_loop.slo, "detected", timed.append)
    first = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    commander = FakeCommander()
    for n in range(2):
        quiet["anomalies"][SVC] = {**anomaly(), "minute": first + timedelta(minutes=n)}
        await watcher_loop.poll(commander)  # type: ignore[arg-type]
    await commander.drain()
    assert timed == [first]


@pytest.mark.parametrize(
    ("blind", "failing", "complete"), [(False, False, True), (True, False, False), (False, True, False)]
)
async def test_a_poll_that_cannot_see_or_judge_is_not_complete(
    db: None, quiet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, blind: bool, failing: bool, complete: bool
) -> None:
    polled: list[bool] = []
    monkeypatch.setattr(watcher_loop.slo, "polled", lambda complete: polled.append(complete))
    if blind:
        quiet["unknown"] = set(watcher_loop.SERVICES)
    if failing:

        async def broken(_service: str) -> None:
            raise RuntimeError("no such model")

        monkeypatch.setattr(watcher_loop, "check_anomalies", broken)
    await watcher_loop.poll(FakeCommander())  # type: ignore[arg-type]
    assert polled == [complete]


@pytest.mark.parametrize(
    ("values", "value", "raised"),
    [
        ([65.6, 65.0, 65.0, 65.6, 65.6, 66.2], 66.2, False),  # settled, with its usual noise
        ([61.8, 62.7, 63.6, 64.4, 65.2, 65.7], 65.7, True),  # still climbing
        ([95.0, 95.0, 95.0, 95.0, 95.0, 95.0], 95.0, True),  # over its limit
    ],
)
async def test_memory_below_its_limit_alerts_only_while_it_grows(
    db: None, quiet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, values: list[float], value: float, raised: bool
) -> None:
    async def history(_service: str, _metric: str, _minutes: int) -> dict[str, Any]:
        return {"values": list(enumerate(values))}

    monkeypatch.setattr(watcher_loop.telemetry, "get_metric_history", history)
    quiet["anomalies"][SVC] = anomaly(value=value)
    c = FakeCommander()
    for _ in range(2):
        await watcher_loop.poll(c)  # type: ignore[arg-type]
    await c.drain()
    assert bool(c.started) is raised
