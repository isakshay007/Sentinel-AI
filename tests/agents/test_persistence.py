"""What the watcher, diagnostician and strategist write to Postgres (real database via the ``db`` fixture)."""

import json
import uuid

import pytest
from sqlalchemy.exc import IntegrityError

from agents import diagnostician_db, strategist_db, watcher_db
from backend.database import SessionLocal
from backend.models import AgentDecision, AuditLog, Incident

pytestmark = pytest.mark.usefixtures("db")

SERVICE = "user-service"

TOOL_CALLS = [
    {"tool": "get_current_metrics", "server": "MetricsMCP", "args": {"service": SERVICE}, "result_summary": "critical"},
    {"tool": "send_notification", "server": "AlertMCP", "result_summary": "delivered_to=3"},
]


def rows(model) -> list:
    with SessionLocal() as s:
        return s.query(model).all()


def watcher_result(**overrides) -> dict:
    result = {
        "incident_id": str(uuid.uuid4()),
        "should_alert": True,
        "analysis": '{"is_incident": true}',
        "summary": "Memory leak detected",
        "severity": "critical",
        "confidence": 0.91,
        "metrics": {
            "health_status": "critical",
            "metrics": {"cpu_percent": 30, "memory_percent": 97, "response_time_ms": 800, "error_rate": 0.1},
            "warnings": ["memory high"],
        },
        "ticket_result": {"ticket": {"id": "TKT-1"}},
        "tool_calls": TOOL_CALLS,
    }
    result.update(overrides)
    return result


# ── watcher_db ─────────────────────────────────────────────────────────────────


def test_persist_watcher_alert_creates_incident_decision_and_audits():
    result = watcher_result()
    watcher_db.persist_watcher_result(result, SERVICE, "memory_leak")

    (incident,) = rows(Incident)
    assert incident.id == result["incident_id"]
    assert incident.title == f"[Watcher] Memory leak detected (#{result['incident_id'][:8]})"
    assert (incident.severity, incident.status, incident.root_cause) == ("critical", "open", "Memory leak detected")
    meta = incident.metadata_
    assert meta["service"] == SERVICE
    assert meta["scenario"] == "memory_leak"
    assert meta["detected_by"] == "watcher_agent"
    assert meta["ticket_id"] == "TKT-1"
    assert meta["tool_calls_count"] == 2
    assert meta["health_status"] == "critical"
    assert meta["metrics_snapshot"]["memory_percent"] == 97
    assert meta["metrics_snapshot"]["gc_pause_ms"] is None
    assert meta["warnings"] == ["memory high"]

    (decision,) = rows(AgentDecision)
    assert (decision.agent_name, decision.decision_type, decision.incident_id) == (
        "watcher",
        "detect",
        result["incident_id"],
    )
    assert decision.confidence == 0.91
    assert json.loads(decision.reasoning) == {
        "analysis": '{"is_incident": true}',
        "summary": "Memory leak detected",
        "severity": "critical",
    }
    assert decision.tool_calls == TOOL_CALLS

    audits = sorted(rows(AuditLog), key=lambda a: a.tool_name)
    assert [a.tool_name for a in audits] == ["get_current_metrics", "send_notification"]
    assert all(a.incident_id == result["incident_id"] for a in audits)
    assert all(a.agent_name == "watcher" and a.action == "mcp_tool_call" for a in audits)
    assert audits[0].input_data == {"service": SERVICE}
    assert audits[1].input_data == {}
    assert audits[1].output_data == {"summary": "delivered_to=3"}


def test_persist_watcher_no_alert_stores_decision_and_unlinked_audits_only():
    result = watcher_result(should_alert=False, incident_id=None)
    watcher_db.persist_watcher_result(result, SERVICE)

    assert rows(Incident) == []
    (decision,) = rows(AgentDecision)
    assert decision.incident_id is None
    assert all(a.incident_id is None for a in rows(AuditLog))
    assert len(rows(AuditLog)) == 2


def test_persist_watcher_alert_without_incident_id_creates_no_incident():
    watcher_db.persist_watcher_result(watcher_result(incident_id=None), SERVICE)
    assert rows(Incident) == []
    assert len(rows(AgentDecision)) == 1


def test_persist_watcher_service_down_result_without_metrics():
    """The service-down shortcut returns metrics=None; persistence must cope."""
    result = watcher_result(metrics=None, ticket_result={}, tool_calls=[])
    watcher_db.persist_watcher_result(result, SERVICE)
    (incident,) = rows(Incident)
    assert incident.metadata_["metrics_snapshot"]["cpu_percent"] is None
    assert incident.metadata_["ticket_id"] is None
    assert incident.metadata_["warnings"] == []


def test_persist_watcher_rolls_back_everything_on_failure():
    result = watcher_result()
    watcher_db.persist_watcher_result(result, SERVICE)

    with pytest.raises(IntegrityError):
        watcher_db.persist_watcher_result(result, SERVICE)  # same incident id again

    assert len(rows(Incident)) == 1
    assert len(rows(AgentDecision)) == 1  # the second decision was rolled back too
    assert len(rows(AuditLog)) == 2


@pytest.mark.anyio
async def test_watcher_run_and_persist(monkeypatch, capsys):
    result = watcher_result()

    async def fake_run_watcher(service, scenario=None):
        return result

    monkeypatch.setattr(watcher_db, "run_watcher", fake_run_watcher)

    assert await watcher_db.run_and_persist(SERVICE, "memory_leak") is result
    assert len(rows(Incident)) == 1
    assert "DB: incident" in capsys.readouterr().out


@pytest.mark.anyio
async def test_watcher_run_and_persist_reports_db_error(monkeypatch, capsys):
    async def fake_run_watcher(service, scenario=None):
        return watcher_result()

    def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(watcher_db, "run_watcher", fake_run_watcher)
    monkeypatch.setattr(watcher_db, "persist_watcher_result", boom)

    result = await watcher_db.run_and_persist(SERVICE)
    assert result["should_alert"] is True
    assert "DB error: db down" in capsys.readouterr().out


# ── diagnostician_db ───────────────────────────────────────────────────────────


DIAG = {
    "incident_id": "inc-diag",
    "root_cause": "Leaked connections",
    "hypothesis": "Pool leak",
    "evidence_summary": "Memory anomalous",
    "diagnosis": {"root_cause_category": "memory_leak"},
    "reasoning_chain": [{"step": "retrieve_similar"}],
    "iteration": 2,
    "similar_incidents": [{"metadata": {"title": "Old leak"}}, {"metadata": {}}, {}],
    "confidence": 0.8,
    "tool_calls": [{"tool": "search_logs", "server": "LogsMCP", "args": {"query": "memory"}, "result_summary": "4"}],
}


def test_persist_diagnostician_result():
    diagnostician_db.persist_diagnostician_result(DIAG)

    (decision,) = rows(AgentDecision)
    assert (decision.agent_name, decision.decision_type, decision.incident_id) == (
        "diagnostician",
        "diagnose",
        "inc-diag",
    )
    assert decision.confidence == 0.8
    reasoning = json.loads(decision.reasoning)
    assert reasoning["root_cause"] == "Leaked connections"
    assert reasoning["iterations"] == 2
    assert reasoning["similar_incidents"] == ["Old leak", None, None]
    (audit,) = rows(AuditLog)
    assert (audit.agent_name, audit.tool_name, audit.mcp_server, audit.incident_id) == (
        "diagnostician",
        "search_logs",
        "LogsMCP",
        "inc-diag",
    )


def test_persist_diagnostician_rolls_back_on_error():
    with pytest.raises(TypeError):
        diagnostician_db.persist_diagnostician_result({**DIAG, "diagnosis": {"bad": {1, 2}}})  # set isn't JSON
    assert rows(AgentDecision) == []
    assert rows(AuditLog) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("pipeline_diag", "persisted"),
    [(None, 0), (DIAG, 1)],
    ids=["no-diagnosis", "diagnosis"],
)
async def test_diagnostician_run_and_persist(monkeypatch, pipeline_diag, persisted):
    async def fake_w2d(service, scenario=None):
        return {"watcher": {}, "diagnostician": pipeline_diag}

    monkeypatch.setattr(diagnostician_db, "watcher_to_diagnostician", fake_w2d)
    result = await diagnostician_db.run_and_persist(SERVICE)
    assert result["diagnostician"] is pipeline_diag
    assert len(rows(AgentDecision)) == persisted


@pytest.mark.anyio
async def test_diagnostician_run_and_persist_reports_db_error(monkeypatch, capsys):
    async def fake_w2d(service, scenario=None):
        return {"watcher": {}, "diagnostician": DIAG}

    def boom(_diag):
        raise RuntimeError("db down")

    monkeypatch.setattr(diagnostician_db, "watcher_to_diagnostician", fake_w2d)
    monkeypatch.setattr(diagnostician_db, "persist_diagnostician_result", boom)
    await diagnostician_db.run_and_persist(SERVICE)
    assert "DB error: db down" in capsys.readouterr().out


# ── strategist_db ──────────────────────────────────────────────────────────────


STRAT = {
    "incident_id": "inc-strat",
    "selected_plan": {"name": "Plan B: Moderate"},
    "plans": [{}, {}, {}],
    "approved_actions": [{"tool": "scale_service"}],
    "pending_actions": [{"tool": "restart_service"}, {"tool": "restart_service"}],
    "execution_results": [{"action": "scale", "status": "executed"}],
    "delegated_tasks": [
        {"action": "scale", "status": "completed", "risk_level": "safe", "task_id": "t1"},
        {"action": "restart", "status": "awaiting_approval", "risk_level": "risky"},
    ],
    "diagnostician_confidence": 0.85,
    "tool_calls": [
        {"tool": "scale_service", "server": "infra_server", "args": {"replicas": 3}, "result_summary": "ok"},
        {"tool": "send_notification", "server": "alert_server", "args": {}, "result_summary": "sent"},
    ],
}


def test_persist_strategist_result():
    strategist_db.persist_strategist_result(STRAT)

    (decision,) = rows(AgentDecision)
    assert (decision.agent_name, decision.decision_type, decision.incident_id) == ("strategist", "plan", "inc-strat")
    assert decision.confidence == 0.85
    reasoning = json.loads(decision.reasoning)
    assert reasoning["selected_plan"] == "Plan B: Moderate"
    assert (reasoning["total_plans"], reasoning["approved_actions"], reasoning["pending_actions"]) == (3, 1, 2)
    assert reasoning["delegated_tasks"] == [
        {"action": "scale", "status": "completed", "risk": "safe"},
        {"action": "restart", "status": "awaiting_approval", "risk": "risky"},
    ]
    audits = rows(AuditLog)
    assert sorted(a.tool_name for a in audits) == ["scale_service", "send_notification"]
    assert all(a.incident_id == "inc-strat" and a.agent_name == "strategist" for a in audits)


def test_persist_strategist_rolls_back_on_error():
    with pytest.raises(TypeError):
        strategist_db.persist_strategist_result({**STRAT, "execution_results": [object()]})
    assert rows(AgentDecision) == []


@pytest.mark.anyio
@pytest.mark.parametrize(("pipeline_strat", "persisted"), [(None, 0), (STRAT, 1)], ids=["no-strategy", "strategy"])
async def test_strategist_run_and_persist(monkeypatch, pipeline_strat, persisted):
    async def fake_full_pipeline(service, scenario=None):
        return {"watcher": {}, "diagnostician": None, "strategist": pipeline_strat}

    monkeypatch.setattr(strategist_db, "full_pipeline", fake_full_pipeline)
    result = await strategist_db.run_and_persist(SERVICE)
    assert result["strategist"] is pipeline_strat
    assert len(rows(AgentDecision)) == persisted


@pytest.mark.anyio
async def test_strategist_run_and_persist_reports_db_error(monkeypatch, capsys):
    async def fake_full_pipeline(service, scenario=None):
        return {"strategist": STRAT}

    def boom(_strat):
        raise RuntimeError("db down")

    monkeypatch.setattr(strategist_db, "full_pipeline", fake_full_pipeline)
    monkeypatch.setattr(strategist_db, "persist_strategist_result", boom)
    await strategist_db.run_and_persist(SERVICE)
    assert "DB error: db down" in capsys.readouterr().out
