"""
SentinelAI — Human-in-the-loop API.

A risky or dangerous plan pauses its incident's graph (LangGraph ``interrupt``) and leaves a row in
``approvals``. Approving or rejecting records the decision once (a conditional update, so two clicks cannot
both win) and resumes the graph with it; the Executor and Verifier then run inside the graph. Escalated
incidents take a human's decision the same way.
"""

import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel

from backend.database import SessionLocal
from backend.limiter import limiter
from backend.models import Approval as ApprovalModel

router = APIRouter(prefix="/api", tags=["approvals"])
logger = logging.getLogger(__name__)


class ApprovalRequest(BaseModel):
    id: str
    incident_id: str | None = None
    agent_name: str
    action: str
    tool: str
    tool_args: dict
    risk_level: str
    service: str
    status: str = "pending"
    requested_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    reason: str | None = None


class ApprovalDecision(BaseModel):
    decided_by: str = "human_operator"
    reason: str | None = None


def _row_to_request(row) -> ApprovalRequest:
    return ApprovalRequest(
        id=row.id,
        incident_id=row.incident_id,
        agent_name=row.agent_name,
        action=row.action,
        tool=row.tool,
        tool_args=row.tool_args or {},
        risk_level=row.risk_level or "risky",
        service=row.service or "",
        status=row.status or "pending",
        requested_at=row.requested_at.isoformat() if row.requested_at else "",
        decided_at=row.decided_at.isoformat() if row.decided_at else None,
        decided_by=row.decided_by,
        reason=row.reason,
    )


def add_approval_request(
    incident_id: str,
    agent_name: str,
    action: str,
    tool: str,
    tool_args: dict,
    risk_level: str,
    service: str,
    id: str | None = None,
    requested_at: datetime | None = None,
) -> ApprovalRequest:
    """Add approval request to DB. Called by Strategist or pipeline API."""
    approval_id = id or str(uuid.uuid4())
    logger.info(
        "[APPROVAL] Created approval request: id=%s tool=%s service=%s incident_id=%s",
        approval_id[:12],
        tool,
        service,
        incident_id[:8] if incident_id else "N/A",
    )
    db = SessionLocal()
    try:
        existing = db.query(ApprovalModel).filter(ApprovalModel.id == approval_id).first()
        if existing:
            logger.warning("Duplicate approval_id %s - skipping (idempotent)", approval_id[:12])
            return _row_to_request(existing)
        row = ApprovalModel(
            id=approval_id,
            incident_id=incident_id or None,
            agent_name=agent_name,
            action=action,
            tool=tool,
            tool_args=tool_args,
            risk_level=risk_level,
            service=service,
            status="pending",
            **({"requested_at": requested_at} if requested_at else {}),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        logger.info("Approval created: %s (incident=%s)", action[:50], (incident_id or "N/A")[:8])
        logger.info(
            "[DEMO] Approval created | tool=%s | service=%s | incident_id=%s", tool, service, (incident_id or "N/A")[:8]
        )
        return _row_to_request(row)
    finally:
        db.close()


def get_pending() -> list[ApprovalRequest]:
    db = SessionLocal()
    try:
        rows = db.query(ApprovalModel).filter(ApprovalModel.status == "pending").all()
        return [_row_to_request(r) for r in rows]
    finally:
        db.close()


def clear_approval_store(all_: bool = False) -> None:
    """Clear approvals. all_=False: pending only (run-scenario). all_=True: all (dev reset)."""
    db = SessionLocal()
    try:
        if all_:
            db.query(ApprovalModel).delete()
        else:
            db.query(ApprovalModel).filter(ApprovalModel.status == "pending").delete()
        db.commit()
    finally:
        db.close()


def get_all() -> list[ApprovalRequest]:
    db = SessionLocal()
    try:
        rows = db.query(ApprovalModel).order_by(ApprovalModel.requested_at.desc()).all()
        return [_row_to_request(r) for r in rows]
    finally:
        db.close()


def get_by_id(action_id: str) -> ApprovalRequest | None:
    db = SessionLocal()
    try:
        row = db.query(ApprovalModel).filter(ApprovalModel.id == action_id).first()
        return _row_to_request(row) if row else None
    finally:
        db.close()


def update_approval_status(action_id: str, status: str, decided_by: str, reason: str | None = None) -> bool:
    db = SessionLocal()
    try:
        row = db.query(ApprovalModel).filter(ApprovalModel.id == action_id).first()
        if not row:
            return False
        row.status = status
        row.decided_at = datetime.now(UTC)
        row.decided_by = decided_by
        row.reason = reason
        db.commit()
        return True
    finally:
        db.close()


# =============================================================================
# API ENDPOINTS
# =============================================================================


@router.get("/approvals")
def list_pending_approvals():
    """List all pending approval requests. Explicitly filters by status=pending."""
    pending = [r for r in get_pending() if r.status == "pending"]
    return {
        "total_pending": len(pending),
        "approvals": [r.model_dump() for r in pending],
    }


def _decide_once(action_id: str, status: str, decided_by: str, reason: str | None) -> bool:
    """Move a pending approval to ``status``; False if it was no longer pending (someone else decided)."""
    db = SessionLocal()
    try:
        n = (
            db.query(ApprovalModel)
            .filter(ApprovalModel.id == action_id, ApprovalModel.status == "pending")
            .update(
                {"status": status, "decided_at": datetime.now(UTC), "decided_by": decided_by, "reason": reason},
                synchronize_session=False,
            )
        )
        db.commit()
        return n == 1
    finally:
        db.close()


def _commander():
    from agents.commander import current

    c = current()
    if c is None:
        raise HTTPException(status_code=503, detail="The Incident Commander is not running")
    return c


async def decide(action_id: str, approved: bool, decided_by: str, reason: str | None) -> ApprovalRequest:
    """Record a human's answer and hand it to the waiting incident (console and Slack both come here)."""
    commander = _commander()
    req = get_by_id(action_id)
    if not req:
        raise HTTPException(status_code=404, detail=f"Approval {action_id} not found")
    status = "approved" if approved else "rejected"
    if not _decide_once(action_id, status, decided_by, reason):
        raise HTTPException(status_code=400, detail=f"Action already {(get_by_id(action_id) or req).status}")
    from backend import incident_service

    try:
        incident_service.emit_incident_event(
            req.incident_id, "approval", {"action_id": action_id, "status": status, "by": decided_by, "reason": reason}
        )
    except Exception:  # the decision is recorded on the approval row; the event is the timeline's copy
        logger.warning("Could not emit the approval event for %s", action_id, exc_info=True)
    logger.info("[APPROVAL] %s %s by %s", action_id[:12], status, decided_by)
    if req.incident_id:
        commander.nudge()  # the row says it all: the process that acts reads the answer there
    return get_by_id(action_id) or req


@router.post("/approve/{action_id}")
@limiter.limit("30/minute")
async def approve_action(request: Request, action_id: str, decision: ApprovalDecision | None = Body(default=None)):
    """Approve a pending plan. The incident's graph resumes and runs it (Executor, then Verifier)."""
    decided_by = decision.decided_by if decision else "human_operator"
    req = await decide(action_id, True, decided_by, decision.reason if decision else None)
    return {
        "status": "approved",
        "action_id": action_id,
        "action": req.action,
        "tool": req.tool,
        "risk_level": req.risk_level,
        "decided_by": decided_by,
        "message": "Approved; the Incident Commander is running the plan.",
        "incident_id": req.incident_id or "",
    }


@router.post("/reject/{action_id}")
@limiter.limit("30/minute")
async def reject_action(request: Request, action_id: str, decision: ApprovalDecision | None = Body(default=None)):
    """Reject a pending plan. The incident tries its next plan, or escalates and pages the on-call engineer."""
    decided_by = decision.decided_by if decision else "human_operator"
    reason_val = (decision.reason if decision else None) or "Rejected by operator"
    req = await decide(action_id, False, decided_by, reason_val)
    return {"status": "rejected", "action_id": action_id, "action": req.action, "reason": reason_val}


class HumanDecision(BaseModel):
    action: str  # "plan": run plans[plan]; "resolved": a human fixed it
    plan: int | None = None
    decided_by: str = "human_operator"
    note: str | None = None


@router.get("/incidents/{incident_id}/waiting")
async def incident_waiting(incident_id: str):
    """What the incident waits for: an approval, a service lock, a human after escalation; or null."""
    return {"incident_id": incident_id, "waiting": await _commander().waiting_on(incident_id)}


@router.post("/incidents/{incident_id}/decide")
@limiter.limit("30/minute")
async def decide_escalation(request: Request, incident_id: str, decision: HumanDecision):
    """A human's answer to an escalated incident: run one of its plans, or mark it fixed."""
    commander = _commander()
    waiting = await commander.waiting_on(incident_id)
    if not waiting or waiting.get("type") != "escalation":
        raise HTTPException(status_code=409, detail="The incident is not waiting for a human decision")
    from backend.incident_service import emit_incident_event

    answer = {"action": decision.action, "plan": decision.plan, "by": decision.decided_by, "note": decision.note}
    if not await commander.answer(incident_id, answer):
        raise HTTPException(status_code=409, detail="Somebody else has just decided about this incident")
    emit_incident_event(incident_id, "human_decision", answer)
    return {"status": "accepted", "incident_id": incident_id, **answer}


@router.get("/approvals/history")
def approval_history():
    """Get all approval requests with their decisions."""
    all_requests = get_all()
    return {
        "total": len(all_requests),
        "pending": len([r for r in all_requests if r.status == "pending"]),
        "approved": len([r for r in all_requests if r.status == "approved"]),
        "rejected": len([r for r in all_requests if r.status == "rejected"]),
        "history": [r.model_dump() for r in all_requests],
    }
