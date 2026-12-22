"""Scribe: tells people what is happening and remembers what happened.

P3-T1 baseline: one notification per milestone (approval needed, escalated, resolved) through the notifier
port, and a short outcome written to memory at the end. P3-T11 adds the postmortem draft.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from agents.ports import Ports
from agents.schemas import Plan

logger = logging.getLogger(__name__)


async def announce(ports: Ports, incident_id: str, kind: str, text: str, **extra: Any) -> None:
    payload: dict[str, Any] = {}
    plan = extra.get("plan")
    if isinstance(plan, Plan):
        payload["plan"] = plan.model_dump(mode="json")
    if extra.get("plans"):
        payload["plans"] = [p.get("title") for p in extra["plans"]]
    try:
        await ports.notifier.post(incident_id, text, kind=kind, **payload)
    except Exception:  # a notification failure never stops the incident
        logger.exception("[SCRIBE] notification for %s failed", incident_id[:8])


async def postmortem(ports: Ports, state: dict[str, Any]) -> dict[str, Any]:
    from agents.commander import _update_incident

    iid = state["incident_id"]
    service = state["signal"]["service"]
    outcome = state.get("outcome") or ""
    summary = f"{service}: {state['signal'].get('summary', '')} → {outcome}".strip()
    await asyncio.to_thread(_update_incident, iid, postmortem={"summary": summary})
    await ports.memory.add("outcome", summary, {"incident_id": iid, "service": service, "effective": True})
    return {"summary": summary}
