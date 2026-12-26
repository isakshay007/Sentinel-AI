"""
SentinelAI — Incident State Machine
Manages valid status transitions for incidents.
Emits lifecycle events (#9, #19).
"""

import logging
from datetime import UTC, datetime

from backend.database import SessionLocal
from backend.models import Approval as ApprovalModel
from backend.models import Incident, IncidentEvent

logger = logging.getLogger(__name__)

# The incident state machine of docs/v2/ARCHITECTURE.md. ``queued`` is AwaitingLock: another incident holds the
# service. ``grouped`` joins a parent incident (a cascade). Postmortem is a step after ``resolved``, not a state.
# ``open`` and ``investigating`` were the v1 states; rows still in them stay readable.
VALID_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "detected": ("triaged",),
    "triaged": ("dismissed", "investigating", "escalated", "grouped"),
    "investigating": ("diagnosed", "escalated", "resolved"),
    "diagnosed": ("planned", "escalated"),
    "planned": ("policy_check", "escalated"),
    "policy_check": ("executing", "awaiting_approval", "queued", "escalated"),
    "queued": ("policy_check", "investigating", "resolved", "escalated"),  # the lock's holder may have fixed it
    "awaiting_approval": ("executing", "policy_check", "escalated"),
    "executing": ("verifying", "escalated"),
    "verifying": ("resolved", "investigating", "escalated"),
    "resolved": ("triaged",),  # recurs within the reopen window
    "escalated": ("policy_check", "resolved"),  # a human picks a plan, or fixed it
    "dismissed": (),
    "grouped": (),
    "open": ("triaged", "investigating", "resolved"),
}
INCIDENT_STATES = tuple(VALID_TRANSITIONS)
DONE_STATES = ("resolved", "dismissed", "grouped")
# Everything not done is shown as open in the console, escalated included: it waits for a human.
ACTIVE_STATES = tuple(s for s in INCIDENT_STATES if s not in DONE_STATES)


def can_transition(current: str, new: str) -> bool:
    """Check if transition from current to new status is valid."""
    if current not in VALID_TRANSITIONS:
        return False
    return new in VALID_TRANSITIONS[current]


def transition_incident_status(incident_id: str, new_status: str, reason: str | None = None) -> bool:
    """
    Transition incident to new status if valid.
    Returns True if transition was applied, False otherwise.
    """
    db = SessionLocal()
    try:
        inc = db.query(Incident).filter(Incident.id == incident_id).first()
        if not inc:
            return False
        current = inc.status or "detected"
        if not can_transition(current, new_status):
            logger.warning("Invalid transition for incident %s: %s → %s (rejected)", incident_id, current, new_status)
            return False
        inc.status = new_status
        logger.info("Incident %s transitioned: %s → %s", incident_id, current, new_status)
        if new_status == "triaged" and current == "resolved":
            inc.resolved_at = None  # reopened
        if new_status == "resolved":
            inc.resolved_at = datetime.now(UTC)
            # Fix 5: cancel all pending approvals for this incident
            stale = (
                db.query(ApprovalModel)
                .filter(ApprovalModel.incident_id == incident_id, ApprovalModel.status == "pending")
                .all()
            )
            for row in stale:
                row.status = "cancelled"
                row.decided_at = datetime.now(UTC)
                row.decided_by = "system"
                row.reason = "Incident resolved — approval expired"
            if stale:
                logger.info("Cancelled %d stale approvals for resolved incident %s", len(stale), incident_id[:12])

        # Emit lifecycle event
        ev = IncidentEvent(
            incident_id=incident_id,
            event_type="status_transition",
            payload={"from": current, "to": new_status, **({"reason": reason} if reason else {})},
        )
        db.add(ev)
        db.commit()

        return True
    except Exception as e:
        db.rollback()
        logger.exception("Transition failed for incident %s: %s", incident_id, e)
        return False
    finally:
        db.close()


def record_llm_usage(incident_id: str, usage: dict) -> bool:
    """Store what the incident's agents spent on LLM calls (``metadata.llm``) and emit an ``llm_usage`` event."""
    db = SessionLocal()
    try:
        inc = db.query(Incident).filter(Incident.id == incident_id).first()
        if not inc:
            return False
        inc.metadata_ = {**(inc.metadata_ or {}), "llm": usage}  # reassign: JSON columns do not track mutation
        db.add(IncidentEvent(incident_id=incident_id, event_type="llm_usage", payload=usage))
        db.commit()
        return True
    except Exception as e:
        db.rollback()
        logger.exception("Recording LLM usage failed for incident %s: %s", incident_id, e)
        return False
    finally:
        db.close()


def emit_incident_event(incident_id: str | None, event_type: str, payload: dict) -> None:
    """Emit event to single event store (#9, #19). Called from approval flow."""
    db = SessionLocal()
    try:
        ev = IncidentEvent(incident_id=incident_id, event_type=event_type, payload=payload)
        db.add(ev)
        db.commit()
    except Exception as e:
        logger.exception("Failed to emit event: %s", e)
        db.rollback()
    finally:
        db.close()
