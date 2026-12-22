"""Reading an incident back from the database in the situation tests."""

from __future__ import annotations

from typing import Any

from agents.schemas import Signal
from backend.database import SessionLocal
from backend.models import Approval, ExecutedAction, Incident, IncidentEvent


def incident(incident_id: str) -> Incident:
    db = SessionLocal()
    try:
        inc = db.get(Incident, incident_id)
        assert inc is not None
        db.expunge(inc)
        return inc
    finally:
        db.close()


def statuses(incident_id: str) -> list[str]:
    """Every status the incident went through, in order."""
    db = SessionLocal()
    try:
        rows = (
            db.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id, IncidentEvent.event_type == "status_transition")
            .order_by(IncidentEvent.created_at)
            .all()
        )
        return ["detected", *[r.payload["to"] for r in rows]]
    finally:
        db.close()


def events(incident_id: str, kind: str) -> list[dict[str, Any]]:
    db = SessionLocal()
    try:
        rows = (
            db.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id, IncidentEvent.event_type == kind)
            .order_by(IncidentEvent.created_at)
            .all()
        )
        return [r.payload for r in rows]
    finally:
        db.close()


def approvals(incident_id: str) -> list[Approval]:
    db = SessionLocal()
    try:
        rows = db.query(Approval).filter(Approval.incident_id == incident_id).order_by(Approval.requested_at).all()
        for r in rows:
            db.expunge(r)
        return rows
    finally:
        db.close()


def actions(incident_id: str) -> list[ExecutedAction]:
    db = SessionLocal()
    try:
        rows = db.query(ExecutedAction).filter(ExecutedAction.incident_id == incident_id).all()
        for r in rows:
            db.expunge(r)
        return rows
    finally:
        db.close()


def signal(service: str = "cart", **anomalies: float) -> Signal:
    """A metrics signal with one anomaly per keyword (``up=0`` for a down service)."""
    from backend.telemetry import thresholds

    limits = {**thresholds(service), "up": 1}
    rows = [{"metric": m, "value": v, "threshold": limits.get(m), "severity": "critical"} for m, v in anomalies.items()]
    flat = {"cpu_percent": 10.0, "memory_percent": 30.0, "response_time_ms": 20.0, "error_rate": 0.0, "up": 1}
    flat.update(anomalies)
    source = "liveness" if anomalies.get("up") == 0 else "metrics"
    return Signal(
        service=service,
        source=source,
        severity="critical",
        anomalies=rows,
        metrics=flat,
        summary=", ".join(f"{m}={v}" for m, v in anomalies.items()),
    )
