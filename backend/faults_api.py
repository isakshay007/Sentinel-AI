"""
SentinelAI — fault injection for the console (development only).

Injects and recovers the faults in `faults/` (Chaos Mesh, feature flags, a bad rollout) on the demo, so a
human can start an incident from the console. Mounted only when SENTINEL_DEV_MODE=1, and it acts through the
kube context named in SENTINEL_FAULT_CONTEXT with the operator's own kubectl. Sentinel's agents never reach
it: their ServiceAccount cannot create chaos experiments or edit ConfigMaps (THREAT_MODEL T14).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.background import spawn
from backend.limiter import limiter
from faults import catalog, journal, runner

router = APIRouter(prefix="/api/faults", tags=["faults"])
logger = logging.getLogger(__name__)


def _context() -> str:
    return os.getenv("SENTINEL_FAULT_CONTEXT", "")


def _kubectl() -> runner.Kubectl:
    if not _context():
        raise HTTPException(status_code=503, detail="Set SENTINEL_FAULT_CONTEXT to the demo's kube context")
    return runner.Kubectl(_context())


def _fault(fault_id: str) -> catalog.Fault:
    try:
        return catalog.get(fault_id)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


def _audit(action: str, fault: catalog.Fault, output: dict[str, Any]) -> None:
    from backend.database import SessionLocal
    from backend.models import AuditLog

    db = SessionLocal()
    try:
        db.add(
            AuditLog(
                agent_name="chaos_injector",
                action=f"{action}_{fault.id}",
                mcp_server=None,
                tool_name=f"faults/{fault.mechanism}",
                input_data={"fault": fault.id, "target": fault.target, "context": _context()},
                output_data=output,
            )
        )
        db.commit()
    finally:
        db.close()


async def _run(action: str, fault: catalog.Fault, kubectl: runner.Kubectl) -> None:
    """Flags and rollouts wait for the change to take effect (minutes), so this runs in the background."""
    step = runner.inject if action == "inject" else runner.recover
    try:
        await asyncio.to_thread(step, fault, kubectl)
        await journal.record("inject" if action == "inject" else "recover", fault, source="console")
        output: dict[str, Any] = {"status": "done"}
        logger.info("[FAULTS] %s %s done", action, fault.id)
    except Exception as e:
        output = {"status": "failed", "error": str(e)[:500]}
        logger.error("[FAULTS] %s %s failed: %s", action, fault.id, e)
    _audit(action, fault, output)


@router.get("")
def list_faults() -> dict[str, Any]:
    """The fault catalog, for the console's dialog."""
    return {
        "context": _context() or None,
        "faults": [
            {
                "id": f.id,
                "mechanism": f.mechanism,
                "target": f.target,
                "slos": list(f.slos),
                "description": f.description,
                "v1": f.v1,
            }
            for f in catalog.FAULTS
        ],
    }


@router.get("/active")
async def active_faults() -> dict[str, Any]:
    kubectl = _kubectl()
    try:
        return {"active": await asyncio.to_thread(runner.active, kubectl)}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"kubectl failed: {str(e)[:300]}") from e


@router.post("/{fault_id}/inject", status_code=202)
@limiter.limit("10/minute")
async def inject_fault(request: Request, fault_id: str) -> dict[str, Any]:
    fault, kubectl = _fault(fault_id), _kubectl()
    logger.info("[DEMO] Fault injected | fault=%s | target=%s", fault.id, fault.target)
    spawn(_run("inject", fault, kubectl))
    return {"status": "injecting", "fault": fault.id, "target": fault.target, "mechanism": fault.mechanism}


@router.post("/{fault_id}/recover", status_code=202)
@limiter.limit("10/minute")
async def recover_fault(request: Request, fault_id: str) -> dict[str, Any]:
    fault, kubectl = _fault(fault_id), _kubectl()
    spawn(_run("recover", fault, kubectl))
    return {"status": "recovering", "fault": fault.id, "target": fault.target}
