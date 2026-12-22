"""Always-on watcher loop: liveness from the Kubernetes API, anomaly streaks, dedup/cascade rules, cooldown, auto-resolve, and the
pipeline runner that persists results and registers approvals.

The infinite loop is driven for a fixed number of cycles by swapping the module's ``asyncio`` for a namespace
whose ``sleep`` raises ``StopLoop`` once the requested cycles are done. Nothing here touches the network.
"""

import asyncio
import types
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

import backend.database
from agents import watcher_loop
from backend import background
from backend.database import SessionLocal
from backend.models import AgentDecision, Approval, AuditLog, Incident, IncidentEvent

pytestmark = pytest.mark.anyio

SVC = "checkout"
ANOMALY = {
    "service": SVC,
    "anomalies": [{"metric": "memory_percent", "value": 95, "threshold": 80, "severity": "warning"}],
    "worst_severity": "warning",
    "detection_metrics": {"memory_percent": 95, "up": 1},
}
REAL_SLEEP = asyncio.sleep
REAL_GET_OPEN = watcher_loop.get_open_incident_for_service


class StopLoop(Exception):
    pass


@pytest.fixture(autouse=True)
def fresh_loop_state(monkeypatch):
    """Isolate the module-level streak/cooldown state and make the loop start immediately."""
    monkeypatch.setattr(watcher_loop, "_anomaly_streak", {})
    monkeypatch.setattr(watcher_loop, "_healthy_streak", {})
    monkeypatch.setattr(watcher_loop, "_cooldown", {})
    monkeypatch.setattr(watcher_loop, "_pipeline_running", set())
    monkeypatch.setattr(watcher_loop, "_last_check", None)
    monkeypatch.setattr(watcher_loop, "SERVICES", [SVC])
    monkeypatch.setattr(watcher_loop, "STARTUP_GRACE_SECONDS", 0)


class LoopHarness:
    """Patches the loop's collaborators and runs ``watcher_loop()`` for N cycles."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.pipeline_runs: list[tuple[str, dict]] = []
        self.anomaly_checks: list[str] = []
        self.open_incidents: set[str] = set()
        self.db_error: BaseException | None = None
        self.liveness: dict[str, dict | None] = {}
        self.anomalies: Callable[[str, int], dict | None] = lambda svc, n: None
        self.pipeline_error: BaseException | None = None

        async def check_anomalies(service: str) -> dict | None:
            self.anomaly_checks.append(service)
            return self.anomalies(service, len([s for s in self.anomaly_checks if s == service]))

        async def liveness(service: str) -> dict | None:
            return self.liveness.get(service)

        def open_incident(service: str):
            if self.db_error:
                raise self.db_error
            return object() if service in self.open_incidents else None

        async def pipeline(service: str, anomaly: dict) -> None:
            self.pipeline_runs.append((service, anomaly))
            if self.pipeline_error:
                raise self.pipeline_error

        monkeypatch.setattr(watcher_loop, "check_anomalies", check_anomalies)
        monkeypatch.setattr(watcher_loop, "_check_service_liveness", liveness)
        monkeypatch.setattr(watcher_loop, "get_open_incident_for_service", open_incident)
        monkeypatch.setattr(watcher_loop, "_run_full_pipeline_for_service", pipeline)

    async def run(self, cycles: int) -> None:
        sleeps = 0

        async def fake_sleep(_seconds: float) -> None:
            nonlocal sleeps
            sleeps += 1
            for _ in range(5):  # let spawned pipeline tasks run to completion
                await REAL_SLEEP(0)
            if sleeps > cycles:  # first sleep is INITIAL_DELAY, then one per cycle
                raise StopLoop

        self.monkeypatch.setattr(watcher_loop, "asyncio", types.SimpleNamespace(sleep=fake_sleep))
        with pytest.raises(StopLoop):
            await watcher_loop.watcher_loop()
        pending = list(background._background_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture
def loop(monkeypatch) -> LoopHarness:
    return LoopHarness(monkeypatch)


# ── watcher_loop(): anomaly streaks ────────────────────────────────────────────


async def test_single_anomalous_poll_does_not_trigger(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    await loop.run(cycles=1)
    assert loop.pipeline_runs == []
    assert watcher_loop._anomaly_streak[SVC] == 1
    assert watcher_loop._last_check is not None


async def test_two_consecutive_anomalies_trigger_pipeline_then_cooldown(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    await loop.run(cycles=2)

    assert loop.pipeline_runs == [(SVC, ANOMALY)]
    assert watcher_loop._anomaly_streak[SVC] == 0
    assert watcher_loop._cooldown[SVC] == 1
    assert watcher_loop._pipeline_running == set()


async def test_cooldown_skips_the_next_cycle(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    await loop.run(cycles=3)
    assert loop.anomaly_checks == [SVC, SVC]  # third cycle skipped by cooldown
    assert watcher_loop._cooldown[SVC] == 0
    assert len(loop.pipeline_runs) == 1


async def test_healthy_poll_resets_anomaly_streak(loop):
    loop.anomalies = lambda svc, n: ANOMALY if n in (1, 3) else None
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []
    assert watcher_loop._anomaly_streak[SVC] == 1


async def test_existing_open_incident_suppresses_pipeline(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    loop.open_incidents = {SVC}
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []
    assert watcher_loop._anomaly_streak[SVC] == 3


async def test_already_running_pipeline_is_not_started_twice(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    watcher_loop._pipeline_running.add(SVC)
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []


async def test_cascading_failure_skips_downstream_service(loop, monkeypatch):
    monkeypatch.setattr(watcher_loop, "SERVICES", ["checkout"])
    loop.anomalies = lambda svc, n: {**ANOMALY, "service": svc}
    loop.open_incidents = {"payment"}  # checkout calls payment
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []
    assert watcher_loop._anomaly_streak["checkout"] == 0


async def test_dependency_with_running_pipeline_is_a_cascade_too(loop, monkeypatch):
    """valkey-cart's pipeline has started but not yet written its incident: cart waits for it."""
    monkeypatch.setattr(watcher_loop, "SERVICES", ["cart"])
    watcher_loop._pipeline_running.add("valkey-cart")
    loop.anomalies = lambda svc, n: {**ANOMALY, "service": svc}
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []


def test_dependency_graph_names_only_watched_services():
    from backend.telemetry import SERVICES

    named = set(watcher_loop.DEPENDENCIES) | {d for deps in watcher_loop.DEPENDENCIES.values() for d in deps}
    assert named <= set(SERVICES)


async def test_service_without_dependencies_is_not_cascade_checked(loop, monkeypatch):
    monkeypatch.setattr(watcher_loop, "SERVICES", ["payment"])
    loop.anomalies = lambda svc, n: {**ANOMALY, "service": svc}
    loop.open_incidents = {"valkey-cart"}
    await loop.run(cycles=2)
    assert [s for s, _ in loop.pipeline_runs] == ["payment"]


async def test_dedup_db_failure_skips_service(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    loop.db_error = RuntimeError("db unavailable")
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []


async def test_check_anomalies_error_resets_streak(loop):
    def flaky(svc: str, n: int) -> dict | None:
        if n == 2:
            raise RuntimeError("prometheus 502")
        return ANOMALY

    loop.anomalies = flaky
    await loop.run(cycles=3)
    assert loop.pipeline_runs == []
    assert watcher_loop._anomaly_streak[SVC] == 1


async def test_pipeline_failure_still_releases_service(loop):
    loop.anomalies = lambda svc, n: ANOMALY
    loop.pipeline_error = RuntimeError("llm down")
    await loop.run(cycles=2)
    assert len(loop.pipeline_runs) == 1
    assert watcher_loop._pipeline_running == set()
    assert watcher_loop._cooldown[SVC] == 1


# ── watcher_loop(): liveness ───────────────────────────────────────────────────

DOWN = {
    "service": SVC,
    "anomalies": [{"metric": "up", "value": 0, "threshold": 1, "severity": "critical"}],
    "worst_severity": "critical",
    "detection_metrics": {"status": "down", "up": 0},
}


async def test_dead_service_triggers_immediately_without_streak(loop):
    loop.liveness = {SVC: DOWN}
    watcher_loop._healthy_streak[SVC] = 2
    await loop.run(cycles=1)
    assert loop.pipeline_runs == [(SVC, DOWN)]
    assert loop.anomaly_checks == []  # Prometheus is not consulted for a dead service
    assert watcher_loop._healthy_streak[SVC] == 0
    assert watcher_loop._cooldown[SVC] == 1
    assert watcher_loop._pipeline_running == set()


async def test_dead_service_inside_startup_grace_is_ignored(loop, monkeypatch):
    monkeypatch.setattr(watcher_loop, "STARTUP_GRACE_SECONDS", 3600)
    loop.liveness = {SVC: DOWN}
    await loop.run(cycles=2)
    assert loop.pipeline_runs == []
    assert loop.anomaly_checks == []


async def test_dead_service_with_open_incident_is_deduped(loop):
    loop.liveness = {SVC: DOWN}
    loop.open_incidents = {SVC}
    await loop.run(cycles=2)
    assert loop.pipeline_runs == []


async def test_dead_service_dedup_failure_skips(loop):
    loop.liveness = {SVC: DOWN}
    loop.db_error = RuntimeError("db unavailable")
    await loop.run(cycles=1)
    assert loop.pipeline_runs == []


async def test_dead_service_pipeline_failure_still_releases_service(loop):
    loop.liveness = {SVC: DOWN}
    loop.pipeline_error = RuntimeError("boom")
    await loop.run(cycles=1)
    assert watcher_loop._pipeline_running == set()
    assert watcher_loop._cooldown[SVC] == 1


async def test_dead_service_already_running_is_not_restarted(loop):
    loop.liveness = {SVC: DOWN}
    watcher_loop._pipeline_running.add(SVC)
    await loop.run(cycles=2)
    assert loop.pipeline_runs == []


# ── watcher_loop(): auto-resolve (real DB) ─────────────────────────────────────


def add_incident(service: str, status: str = "open", minutes_ago: int = 0) -> str:
    incident_id = str(uuid.uuid4())
    with SessionLocal() as s:
        s.add(
            Incident(
                id=incident_id,
                title=f"inc on {service}",
                status=status,
                detected_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
                metadata_={"service": service},
            )
        )
        s.commit()
    return incident_id


def incident_status(incident_id: str) -> str:
    with SessionLocal() as s:
        return s.get(Incident, incident_id).status


@pytest.mark.usefixtures("db")
@pytest.mark.parametrize(("cycles", "expected"), [(2, "investigating"), (3, "resolved")])
async def test_healthy_streak_auto_resolves_open_incident(loop, monkeypatch, cycles, expected):
    monkeypatch.setattr(watcher_loop, "get_open_incident_for_service", REAL_GET_OPEN)
    incident_id = add_incident(SVC, status="investigating")
    loop.anomalies = lambda svc, n: None

    await loop.run(cycles=cycles)

    assert incident_status(incident_id) == expected
    assert watcher_loop._healthy_streak[SVC] == cycles


async def test_auto_resolve_db_failure_is_swallowed(loop):
    loop.anomalies = lambda svc, n: None
    loop.db_error = RuntimeError("db unavailable")
    await loop.run(cycles=4)
    assert watcher_loop._healthy_streak[SVC] == 4


# ── get_open_incident_for_service (real DB) ────────────────────────────────────


@pytest.mark.usefixtures("db")
def test_get_open_incident_for_service_matches_on_metadata_service():
    add_incident("payment")
    add_incident(SVC, status="resolved")
    older = add_incident(SVC, status="open", minutes_ago=30)
    newer = add_incident(SVC, status="investigating", minutes_ago=1)

    found = watcher_loop.get_open_incident_for_service(SVC)

    assert found is not None
    assert found.id == newer  # most recent first
    assert older != newer
    assert watcher_loop.get_open_incident_for_service("frontend") is None


@pytest.mark.usefixtures("db")
def test_get_open_incident_ignores_incidents_without_metadata():
    with SessionLocal() as s:
        s.add(Incident(id="no-meta", title="x", status="open", metadata_=None))
        s.commit()
    assert watcher_loop.get_open_incident_for_service(SVC) is None


# ── liveness from the Kubernetes API ───────────────────────────────────────────


@pytest.fixture
def replicas(monkeypatch):
    """Answer replica_counts(service) from a dict; a value that is an exception is raised."""
    from mcp_servers import k8s_server

    answers: dict = {}

    def counts(service: str):
        value = answers[service]
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(k8s_server, "replica_counts", counts)
    return answers


async def test_liveness_service_with_available_replicas_is_up(replicas):
    replicas[SVC] = (1, 2)
    assert await watcher_loop._check_service_liveness(SVC) is None


@pytest.mark.parametrize("counts", [(0, 1), (0, 0)], ids=["no-replica-available", "scaled-to-zero"])
async def test_liveness_no_available_replica_is_down(replicas, counts):
    replicas["payment"] = counts
    result = await watcher_loop._check_service_liveness("payment")
    assert result == {**DOWN, "service": "payment"}


async def test_liveness_api_error_falls_back_to_metrics(replicas):
    replicas[SVC] = RuntimeError("no kubeconfig")
    assert await watcher_loop._check_service_liveness(SVC) is None


# ── verify_remediation ─────────────────────────────────────────────────────────


@pytest.fixture
def verify_env(monkeypatch):
    """Instant sleeps and scripted anomaly checks for verify_remediation."""
    env = types.SimpleNamespace(results=[])

    async def no_sleep(_s: float) -> None:
        return None

    async def check(service: str):
        return env.results.pop(0)

    monkeypatch.setattr(watcher_loop, "asyncio", types.SimpleNamespace(sleep=no_sleep))
    monkeypatch.setattr(watcher_loop, "check_anomalies", check)
    return env


async def test_verify_remediation_succeeds_after_three_healthy_polls(verify_env):
    verify_env.results = [ANOMALY, None, None, None]
    assert await watcher_loop.verify_remediation(SVC, "inc-1") is True
    assert verify_env.results == []


async def test_verify_remediation_requires_consecutive_healthy_polls(verify_env):
    verify_env.results = [None, None, ANOMALY, None, None, ANOMALY]
    assert await watcher_loop.verify_remediation(SVC, "inc-1") is False
    assert verify_env.results == []


# ── _run_full_pipeline_for_service (real DB) ───────────────────────────────────


def pipeline_result(incident_id: str, pending: int) -> dict:
    pending_actions = [
        {
            "action": f"Restart {SVC}",
            "tool": "restart_service",
            "tool_args": {"service": SVC, "reason": "leak"},
            "risk_level": "risky",
            "approval_id": str(uuid.uuid4()),
        }
        for _ in range(pending)
    ]
    return {
        "watcher": {
            "incident_id": incident_id,
            "should_alert": True,
            "summary": "Memory leak",
            "severity": "critical",
            "confidence": 0.9,
            "metrics": None,
            "ticket_result": {},
            "tool_calls": [{"tool": "send_notification", "server": "AlertMCP", "result_summary": "ok"}],
        },
        "diagnostician": {"incident_id": incident_id, "root_cause": "leak", "confidence": 0.8, "tool_calls": []},
        "strategist": {
            "incident_id": incident_id,
            "selected_plan": {"name": "Plan A"},
            "pending_actions": pending_actions,
            "approved_actions": [],
            "tool_calls": [],
        },
    }


@pytest.fixture
def fake_full_pipeline(monkeypatch):
    from agents import strategist

    calls: list[tuple] = []

    def install(result: dict) -> list[tuple]:
        async def full_pipeline(service, scenario, detection_context=None):
            calls.append((service, scenario, detection_context))
            return result

        monkeypatch.setattr(strategist, "full_pipeline", full_pipeline)
        return calls

    return install


@pytest.mark.usefixtures("db")
async def test_runner_persists_and_registers_approvals(fake_full_pipeline):
    incident_id = str(uuid.uuid4())
    result = pipeline_result(incident_id, pending=2)
    calls = fake_full_pipeline(result)

    await watcher_loop._run_full_pipeline_for_service(SVC, DOWN)

    assert calls == [(SVC, None, DOWN)]
    assert incident_status(incident_id) == "investigating"
    with SessionLocal() as s:
        agents = sorted(d.agent_name for d in s.query(AgentDecision).all())
        approvals = s.query(Approval).all()
        events = s.query(IncidentEvent).all()
        audits = s.query(AuditLog).all()
    assert agents == ["diagnostician", "strategist", "watcher"]
    assert len(audits) == 1
    assert {a.id for a in approvals} == {a["approval_id"] for a in result["strategist"]["pending_actions"]}
    assert all(
        (a.status, a.tool, a.service, a.incident_id, a.agent_name)
        == ("pending", "restart_service", SVC, incident_id, "strategist")
        for a in approvals
    )
    assert [e.payload for e in events if e.event_type == "status_transition"] == [
        {"from": "open", "to": "investigating"}
    ]


@pytest.mark.usefixtures("db")
async def test_runner_stores_the_pipelines_llm_usage_on_the_incident(monkeypatch):
    from agents import strategist
    from backend import llm

    incident_id = str(uuid.uuid4())

    async def full_pipeline(service, scenario, detection_context=None):
        llm._record("gemini-3.5-flash-lite", 10_000, 1_000)  # what the agents' calls report
        llm._record("gemini-3.5-flash", 2_000, 500)
        return pipeline_result(incident_id, pending=1)

    monkeypatch.setattr(strategist, "full_pipeline", full_pipeline)
    await watcher_loop._run_full_pipeline_for_service(SVC, DOWN)

    with SessionLocal() as s:
        stored = s.query(Incident).filter(Incident.id == incident_id).one().metadata_["llm"]
        events = [e.payload for e in s.query(IncidentEvent).all() if e.event_type == "llm_usage"]
    assert stored == {
        "calls": 2,
        "input_tokens": 12_000,
        "output_tokens": 1_500,
        "cost_usd": 0.013,  # (10k x 0.30 + 1k x 2.50 + 2k x 1.50 + 500 x 9.00) per million
        "models": {"gemini-3.5-flash-lite": 1, "gemini-3.5-flash": 1},
    }
    assert events == [stored]


@pytest.mark.usefixtures("db")
async def test_runner_resolves_incident_when_nothing_needs_approval(fake_full_pipeline):
    incident_id = str(uuid.uuid4())
    fake_full_pipeline(pipeline_result(incident_id, pending=0))

    await watcher_loop._run_full_pipeline_for_service(SVC, ANOMALY)

    assert incident_status(incident_id) == "resolved"
    with SessionLocal() as s:
        assert s.query(Approval).count() == 0


@pytest.mark.usefixtures("db")
async def test_runner_without_alert_persists_watcher_decision_only(fake_full_pipeline):
    fake_full_pipeline(
        {"watcher": {"should_alert": False, "tool_calls": []}, "diagnostician": None, "strategist": None}
    )
    await watcher_loop._run_full_pipeline_for_service(SVC, ANOMALY)
    with SessionLocal() as s:
        assert [d.agent_name for d in s.query(AgentDecision).all()] == ["watcher"]
        assert s.query(Incident).count() == 0


@pytest.mark.usefixtures("db")
async def test_runner_stops_when_watcher_persist_fails(fake_full_pipeline, monkeypatch):
    from agents import diagnostician_db, watcher_db

    fake_full_pipeline(pipeline_result(str(uuid.uuid4()), pending=1))

    def boom(*_a, **_k):
        raise RuntimeError("db down")

    def must_not_run(*_a, **_k):
        raise AssertionError("must stop after the watcher persist failure")

    monkeypatch.setattr(watcher_db, "persist_watcher_result", boom)
    monkeypatch.setattr(diagnostician_db, "persist_diagnostician_result", must_not_run)

    await watcher_loop._run_full_pipeline_for_service(SVC, ANOMALY)

    with SessionLocal() as s:
        assert s.query(Approval).count() == 0


@pytest.mark.usefixtures("db")
async def test_runner_continues_past_diag_and_strategist_persist_failures(fake_full_pipeline, monkeypatch):
    from agents import diagnostician_db, strategist_db

    incident_id = str(uuid.uuid4())
    fake_full_pipeline(pipeline_result(incident_id, pending=1))

    def boom(*_a, **_k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(diagnostician_db, "persist_diagnostician_result", boom)
    monkeypatch.setattr(strategist_db, "persist_strategist_result", boom)

    await watcher_loop._run_full_pipeline_for_service(SVC, ANOMALY)

    assert incident_status(incident_id) == "investigating"
    with SessionLocal() as s:
        assert s.query(Approval).count() == 1


@pytest.mark.usefixtures("db")
async def test_runner_survives_status_lookup_failure(fake_full_pipeline, monkeypatch):
    """The final status read is for logging only; a DB error there must not escape."""
    incident_id = str(uuid.uuid4())
    fake_full_pipeline(pipeline_result(incident_id, pending=0))
    calls = {"n": 0}

    class BrokenQuerySession:
        def query(self, *_a):
            raise RuntimeError("read failed")

        def close(self) -> None:
            calls["n"] += 1

    # Persistence modules bound SessionLocal at import; only the runner's late import sees this factory.
    monkeypatch.setattr(backend.database, "SessionLocal", BrokenQuerySession)

    await watcher_loop._run_full_pipeline_for_service(SVC, ANOMALY)

    assert calls["n"] == 1
