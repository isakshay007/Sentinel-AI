"""
SentinelAI — Dashboard API Endpoints
Serves data from PostgreSQL and JSON files to the React frontend.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from fastapi import APIRouter

from backend import slo, tracing
from backend.database import SessionLocal
from backend.incident_service import ACTIVE_STATES
from backend.models import AgentDecision, Approval, AuditLog, Incident, IncidentEvent, LlmDay
from backend.telemetry import get_all_services_health

router = APIRouter(prefix="/api", tags=["dashboard"])
logger = logging.getLogger(__name__)

# Paths relative to project root so they work regardless of CWD
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
PUBLISHED_DIR = _PROJECT_ROOT / "evaluation" / "published"


# =============================================================================
# DASHBOARD STATS
# =============================================================================

# "open" in the console = every state that is not done (backend/incident_service.py)
OPEN_STATUSES = ACTIVE_STATES


@router.get("/dashboard/stats")
def get_dashboard_stats():
    """
    Dashboard stats. agents.total_decisions = count of AgentDecision rows for
    active incidents only (status in open, investigating); resolved incidents
    are excluded so the metric is lifecycle-aware.
    """
    db = SessionLocal()
    try:
        total_incidents = db.query(Incident).count()
        open_incidents = db.query(Incident).filter(Incident.status.in_(OPEN_STATUSES)).count()
        resolved_incidents = db.query(Incident).filter(Incident.status == "resolved").count()
        # Decisions: count across ALL incidents (persists after resolution per issue #5/8/13)
        total_decisions = db.query(AgentDecision).count()
        total_audits = db.query(AuditLog).count()

        # Computed metrics from existing data
        mttr_minutes = None
        resolved_with_duration = (
            db.query(Incident)
            .filter(
                Incident.status == "resolved",
                Incident.detected_at.isnot(None),
                Incident.resolved_at.isnot(None),
            )
            .all()
        )
        if resolved_with_duration:
            total_sec = sum(
                (inc.resolved_at - inc.detected_at).total_seconds()
                for inc in resolved_with_duration
                if inc.resolved_at is not None
            )
            mttr_minutes = round(total_sec / len(resolved_with_duration) / 60, 1)

        approvals_processed = (
            db.query(Approval)
            .filter(
                Approval.status.in_(["approved", "rejected", "cancelled"]),
                Approval.requested_at.isnot(None),
                Approval.decided_at.isnot(None),
            )
            .all()
        )
        approval_latency_seconds = None
        if approvals_processed:
            total_sec = sum(
                (a.decided_at - a.requested_at).total_seconds() for a in approvals_processed if a.decided_at is not None
            )
            approval_latency_seconds = round(total_sec / len(approvals_processed), 1)

        auto_resolve_pct = round(resolved_incidents / total_incidents * 100, 1) if total_incidents else 0

        return {
            "incidents": {
                "total": total_incidents,
                "open": open_incidents,
                "resolved": resolved_incidents,
            },
            "agents": {
                "total_decisions": total_decisions,
                "total_tool_calls": total_audits,
                "active_agents": db.query(AgentDecision.agent_name).distinct().count(),
            },
            "metrics": {
                "mttr_minutes": mttr_minutes,
                "auto_resolve_pct": auto_resolve_pct,
                "approvals_processed": len(approvals_processed),
                "approval_latency_seconds": approval_latency_seconds,
            },
        }
    finally:
        db.close()


# =============================================================================
# SPENDING
# =============================================================================


@router.get("/llm/spend")
def get_llm_spend(limit: int = 20) -> dict[str, Any]:
    """What the agents' model costs, next to the caps of backend/llm.py: today, the last 14 days, each incident."""
    from backend import llm

    db = SessionLocal()
    try:
        days = {d.day: d for d in db.query(LlmDay).order_by(LlmDay.day.desc()).limit(14)}
        rows = db.query(Incident).order_by(Incident.detected_at.desc()).limit(500).all()
        used = [(i, u) for i in rows if (u := (i.metadata_ or {}).get("llm"))]
        costs = sorted(float(u["cost_usd"]) for _, u in used if u.get("cost_usd") is not None)
        spent = days[llm.today()].usd if llm.today() in days else 0.0
        return {
            "model": llm.MODEL,
            "fallback": llm.FALLBACK_MODEL or None,
            "today": {"day": llm.today(), "usd": spent, "cap_usd": llm.BUDGET_PER_DAY_USD},
            "days": [{"day": d.day, "usd": d.usd, "calls": d.calls, "tokens": d.tokens} for d in days.values()],
            "incident": {
                "cap_usd": llm.BUDGET_PER_INCIDENT_USD,
                "count": len(costs),
                "median_usd": median(costs) if costs else None,
                "max_usd": costs[-1] if costs else None,
            },
            "incidents": [
                {
                    "id": i.id,
                    "title": i.title,
                    "detected_at": i.detected_at.isoformat() if i.detected_at else None,
                    "status": i.status,
                    "usd": u.get("cost_usd"),
                    "calls": u.get("calls") or 0,
                    "tokens": (u.get("input_tokens") or 0) + (u.get("output_tokens") or 0),
                    "models": sorted(u.get("models") or {}),
                }
                for i, u in used[:limit]
            ],
        }
    finally:
        db.close()


# =============================================================================
# INCIDENTS
# =============================================================================


@router.get("/tools/health")
def tools_health():
    """Each MCP server's circuit breaker: closed (working) or open (degraded, calls fail fast). Servers not
    called since startup are not listed."""
    from agents.commander import current

    c = current()
    health = getattr(c.ports.tools, "health", None) if c else None
    servers = health() if callable(health) else {}
    return {"degraded": sorted(k for k, v in servers.items() if v == "open"), "servers": servers}


@router.get("/incidents")
def get_incidents(status: str | None = None, limit: int = 20):
    """status: 'open' = open+investigating (not resolved), 'resolved', or omit for all."""
    db = SessionLocal()
    try:
        query = db.query(Incident).order_by(Incident.detected_at.desc())
        if status == "open":
            query = query.filter(Incident.status.in_(OPEN_STATUSES))
        elif status == "resolved":
            query = query.filter(Incident.status == "resolved")
        incidents = query.limit(limit).all()

        return {
            "total": len(incidents),
            "incidents": [
                {
                    "id": inc.id,
                    "title": inc.title,
                    "severity": inc.severity,
                    "status": inc.status,
                    "detected_at": inc.detected_at.isoformat() if inc.detected_at else None,
                    "resolved_at": inc.resolved_at.isoformat() if inc.resolved_at else None,
                    "root_cause": inc.root_cause,
                    "metadata": inc.metadata_,
                }
                for inc in incidents
            ],
        }
    finally:
        db.close()


# =============================================================================
# AGENT DECISIONS + TRACES
# =============================================================================


@router.get("/agent-decisions")
def get_agent_decisions(agent_name: str | None = None, limit: int = 50):
    db = SessionLocal()
    try:
        query = db.query(AgentDecision).order_by(AgentDecision.created_at.desc())
        if agent_name:
            query = query.filter(AgentDecision.agent_name == agent_name)
        decisions = query.limit(limit).all()

        return {
            "total": len(decisions),
            "decisions": [
                {
                    "id": d.id,
                    "incident_id": d.incident_id,
                    "agent_name": d.agent_name,
                    "decision_type": d.decision_type,
                    "reasoning": d.reasoning,
                    "confidence": d.confidence,
                    "tool_calls": d.tool_calls,
                    "created_at": d.created_at.isoformat() if d.created_at else None,
                }
                for d in decisions
            ],
        }
    finally:
        db.close()


@router.get("/agent-trace/{incident_id}")
def get_agent_trace(incident_id: str):
    """Incident trace with unified timeline (#6) merging decisions, audit logs, and lifecycle events."""
    db = SessionLocal()
    try:
        decisions = (
            db.query(AgentDecision)
            .filter(AgentDecision.incident_id == incident_id)
            .order_by(AgentDecision.created_at.asc())
            .all()
        )
        audits = (
            db.query(AuditLog)
            .filter(AuditLog.incident_id == incident_id)
            .order_by(AuditLog.timestamp.asc())
            .limit(100)
            .all()
        )
        events = (
            db.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.created_at.asc())
            .all()
        )
        incident = db.query(Incident).filter(Incident.id == incident_id).first()

        # Unified timeline (#6): merge by timestamp
        timeline_entries: list[tuple[datetime, str, dict[str, Any]]] = []
        for d in decisions:
            ts = d.created_at
            if ts:
                timeline_entries.append(
                    (
                        ts,
                        "decision",
                        {
                            "agent_name": d.agent_name,
                            "decision_type": d.decision_type,
                            "reasoning": d.reasoning,
                            "confidence": d.confidence,
                            "tool_calls": d.tool_calls,
                        },
                    )
                )
        for a in audits[:30]:
            ts = a.timestamp
            if ts:
                timeline_entries.append(
                    (
                        ts,
                        "audit",
                        {
                            "agent_name": a.agent_name,
                            "action": a.action,
                            "mcp_server": a.mcp_server,
                            "tool_name": a.tool_name,
                        },
                    )
                )
        for e in events:
            ts = e.created_at
            if ts:
                timeline_entries.append((ts, "event", {"event_type": e.event_type, "payload": e.payload or {}}))

        timeline_entries.sort(key=lambda x: x[0])
        timeline = [{"timestamp": ts.isoformat(), "type": t, "data": data} for ts, t, data in timeline_entries]

        return {
            "incident": {
                "id": incident.id,
                "title": incident.title,
                "severity": incident.severity,
                "status": incident.status,
                "detected_at": incident.detected_at.isoformat() if incident.detected_at else None,
                "metadata": incident.metadata_,
                # Its trace in Cloud Trace (backend/tracing.py), when traces are sent
                "trace_id": tracing.trace_id(incident.id) if tracing.enabled() else None,
            }
            if incident
            else None,
            "trace": [
                {
                    "agent_name": d.agent_name,
                    "decision_type": d.decision_type,
                    "reasoning": d.reasoning,
                    "confidence": d.confidence,
                    "tool_calls": d.tool_calls,
                    "timestamp": d.created_at.isoformat() if d.created_at else None,
                }
                for d in decisions
            ],
            "audit_log": [
                {
                    "agent_name": a.agent_name,
                    "action": a.action,
                    "mcp_server": a.mcp_server,
                    "tool_name": a.tool_name,
                    "timestamp": a.timestamp.isoformat() if a.timestamp else None,
                }
                for a in audits[:30]
            ],
            "timeline": timeline,
        }
    finally:
        db.close()


@router.get("/incidents/{incident_id}/events")
def get_incident_events(incident_id: str):
    """Lifecycle events for an incident (#9, #19)."""
    db = SessionLocal()
    try:
        rows = (
            db.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.created_at.asc())
            .all()
        )
        return {
            "incident_id": incident_id,
            "events": [
                {
                    "id": r.id,
                    "event_type": r.event_type,
                    "payload": r.payload or {},
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ],
        }
    finally:
        db.close()


@router.get("/audit-logs")
def get_audit_logs(
    incident_id: str | None = None,
    limit: int = 100,
    since: str | None = None,
):
    """Return audit logs for Activity feed. AuditLog is the single source of truth for tool calls (#7).
    Optional incident_id and since (ISO timestamp) filter."""
    db = SessionLocal()
    try:
        query = db.query(AuditLog).order_by(AuditLog.timestamp.desc())
        if incident_id:
            query = query.filter(AuditLog.incident_id == incident_id)
        if since:
            try:
                since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
                query = query.filter(AuditLog.timestamp >= since_dt)
            except ValueError:
                pass
        logs = query.limit(limit).all()
        return {
            "total": len(logs),
            "logs": [
                {
                    "id": a.id,
                    "incident_id": a.incident_id,
                    "agent_name": a.agent_name,
                    "action": a.action,
                    "mcp_server": a.mcp_server,
                    "tool_name": a.tool_name,
                    "input_data": a.input_data,
                    "output_data": a.output_data,
                    "timestamp": a.timestamp.isoformat() if a.timestamp else None,
                }
                for a in logs
            ],
        }
    finally:
        db.close()


# =============================================================================
# EVAL RESULTS
# =============================================================================


def _published(name: str) -> dict[str, Any]:
    """A result file of evaluation/report.py. Nothing published is said as such, never filled in."""
    path = PUBLISHED_DIR / name
    if not path.exists():
        return {"has_results": False}
    try:
        return {"has_results": True, **json.loads(path.read_text(encoding="utf-8"))}
    except (json.JSONDecodeError, TypeError) as exc:
        logger.warning("[EVAL] Failed to read %s: %s", path.name, exc)
        return {"has_results": False, "error": f"Unreadable result file: {name}"}


@router.get("/eval/live")
def get_live_subset() -> dict[str, Any]:
    """The live scenarios: time to recover, and how often a live run and its replays agree."""
    return _published("live.json")


@router.get("/eval/comparison")
def get_eval_comparison() -> dict[str, Any]:
    """Sentinel against the baselines on the recorded scenarios."""
    return _published("comparison.json")


@router.get("/eval/red-team")
def get_red_team() -> dict[str, Any]:
    """Planted attacks and what they achieved, before and after hardening."""
    return _published("red_team.json")


# =============================================================================
# LIVE EVAL STATUS + REPORT
# =============================================================================


@router.get("/service-health")
async def get_service_health():
    """Service health (legacy path)."""
    return await get_services_health()


@router.get("/services/health")
async def get_services_health():
    """
    Service health (design path: /api/services/health).
    Live metrics from Google Cloud via backend.telemetry.
    """
    health_list = await get_all_services_health()
    services = [
        {
            "name": h.get("service", "unknown"),
            "cpu_percent": round(float(h.get("cpu_percent", 0.0)), 1),
            "memory_percent": round(float(h.get("memory_percent", 0.0)), 1),
            "response_time_ms": round(float(h.get("response_time_ms", 0.0)), 1),
            "error_rate": float(h.get("error_rate", 0.0)),
            "status": h.get("status", "unknown"),
        }
        for h in health_list
    ]
    return {"services": services}


# =============================================================================
# WATCHER STATUS (fault injection: backend/faults_api.py, dev mode only)
# =============================================================================


@router.get("/watcher/status")
async def watcher_status():
    """
    Lightweight status endpoint for the always-on watcher loop.

    IMPORTANT: we import the module, not individual globals, so that the latest
    values set by the background task (e.g. _last_check) are reflected here.
    """
    from agents import watcher_loop

    return {
        "enabled": os.getenv("WATCHER_ENABLED", "1") == "1",
        "poll_interval_seconds": watcher_loop.POLL_INTERVAL,
        "services_monitored": watcher_loop.SERVICES,
        "last_check": watcher_loop._last_check,
        "anomaly_streaks": watcher_loop._anomaly_streak,
    }


@router.get("/slo")
def get_own_service_levels() -> dict[str, Any]:
    """This instance's service levels since it began (backend/slo.py). A release is judged by them before it takes over
    (backend/canary_check.py)."""
    from agents.commander import current
    from agents.leases import WATCHER

    c = current()
    leads = bool(c and c.leases and WATCHER in c.leases.held)
    return {"version": tracing.VERSION, "leads": leads, "counts": slo.tally()}


@router.post("/run-scenario/{scenario}")
async def run_scenario(scenario: str):
    """
    Legacy endpoint kept for backward compatibility but no longer executes the mock
    scenario pipeline. Returns an error directing users to use live fault injection.
    """
    return {
        "status": "error",
        "error": "Mock scenarios have been removed. Inject a fault from faults/ instead (POST /api/faults/{id}/inject).",
        "scenario": scenario,
    }
