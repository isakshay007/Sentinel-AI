"""Per-service locks: one incident at a time may change a service (situation 9).

A lock is a row in ``service_locks``; the primary key makes taking it atomic. An incident that finds a service
locked waits in the ``queued`` state with ``metadata.waiting_for`` naming the service; the Commander wakes the
oldest waiter when the lock is released.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError

from backend.database import SessionLocal
from backend.models import Incident, ServiceLock


def acquire(services: list[str], incident_id: str) -> str | None:
    """Take every lock or none. Returns the first service another incident holds, or None on success."""
    db = SessionLocal()
    try:
        for service in services:
            row = db.get(ServiceLock, service)
            if row is not None and row.incident_id != incident_id:
                db.rollback()
                return service
            if row is None:
                db.add(ServiceLock(service=service, incident_id=incident_id))
                try:
                    db.flush()
                except IntegrityError:
                    db.rollback()
                    return service
        db.commit()
        return None
    finally:
        db.close()


def release(incident_id: str) -> list[str]:
    """Drop every lock the incident holds; returns the services freed."""
    db = SessionLocal()
    try:
        rows = db.query(ServiceLock).filter(ServiceLock.incident_id == incident_id).all()
        freed = [r.service for r in rows]
        for r in rows:
            db.delete(r)
        db.commit()
        return freed
    finally:
        db.close()


def release_done() -> list[str]:
    """Drop the locks of incidents that are over: their process died between closing them and letting go."""
    from backend.incident_service import DONE_STATES

    db = SessionLocal()
    try:
        done = db.query(Incident.id).filter(Incident.status.in_(DONE_STATES))
        rows = db.query(ServiceLock).filter(ServiceLock.incident_id.in_(done)).all()
        freed = [r.service for r in rows]
        for r in rows:
            db.delete(r)
        db.commit()
        return freed
    finally:
        db.close()


def holder(service: str) -> str | None:
    db = SessionLocal()
    try:
        row = db.get(ServiceLock, service)
        return row.incident_id if row else None
    finally:
        db.close()


def waiters() -> list[tuple[str, str]]:
    """(incident id, service) of every queued incident, oldest first."""
    db = SessionLocal()
    try:
        rows = db.query(Incident).filter(Incident.status == "queued").order_by(Incident.detected_at).all()
        return [(r.id, str((r.metadata_ or {}).get("waiting_for", ""))) for r in rows]
    finally:
        db.close()
