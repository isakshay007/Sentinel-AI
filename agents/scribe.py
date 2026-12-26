"""Scribe: tells people what is happening and remembers what happened.

- **Updates.** One message per milestone (approval needed, escalated, resolved) through the notifier port: the
  incident's timeline always, Slack when it is configured (agents/ports.py), with Approve and Reject buttons on
  an approval request.
- **Postmortem.** When an incident is resolved, a draft postmortem: the facts (timeline, cause and evidence,
  what was done, what did not work) laid out by a template, then written up by the model when one answers.
  It is stored on the incident and in memory, where the Diagnostician finds it next time.

Quarantined evidence (text that tried to instruct the agents) is never passed to the model here either.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from agents.ports import Ports
from agents.schemas import Plan
from agents.untrusted import without_links

logger = logging.getLogger(__name__)

MAX_WORDS = 350

SYSTEM = f"""You are the Scribe of Sentinel, an SRE agent. Write a blameless postmortem draft in Markdown from the
facts given, at most {MAX_WORDS} words, with these sections: Summary, Impact, Timeline, Root cause, Resolution,
What did not work, Follow-ups. Use only the facts given; write "unknown" where a fact is missing. Plain prose,
no preamble."""


def _approval_text(plan: Plan) -> str:
    steps = ", ".join(f"`{a.tool}`" for a in plan.actions)
    radius = ", ".join(plan.blast_radius) or "none"
    lines = [f"*Approval needed ({plan.tier})*: {plan.title}", f"Steps: {steps}. Callers affected: {radius}."]
    if plan.rationale:
        lines.append(f"Why: {plan.rationale}")
    if plan.rollback:
        lines.append(f"Undo if it does not help: `{plan.rollback.tool}`.")
    return "\n".join(lines)


async def announce(ports: Ports, incident_id: str, kind: str, text: str, **extra: Any) -> None:
    payload: dict[str, Any] = {}
    plan = extra.get("plan")
    if isinstance(plan, Plan):
        payload["plan"] = plan.model_dump(mode="json")
        if kind == "approval":
            text = _approval_text(plan)
    if extra.get("approval_id"):
        payload["approval_id"] = extra["approval_id"]
    if extra.get("plans"):
        payload["plans"] = [p.get("title") for p in extra["plans"]]
    try:
        await ports.notifier.post(incident_id, text, kind=kind, **payload)
    except Exception:  # a notification failure never stops the incident
        logger.exception("[SCRIBE] notification for %s failed", incident_id[:8])


# --- postmortem ------------------------------------------------------------------------------------------


def _timeline(incident_id: str) -> list[dict[str, Any]]:
    from backend.database import SessionLocal
    from backend.models import IncidentEvent

    kinds = ("status_transition", "approval", "undo", "reopened", "human_decision")
    with SessionLocal() as db:
        rows = (
            db.query(IncidentEvent)
            .filter(IncidentEvent.incident_id == incident_id, IncidentEvent.event_type.in_(kinds))
            .order_by(IncidentEvent.created_at)
            .all()
        )
        return [{"at": r.created_at, "type": r.event_type, **(r.payload or {})} for r in rows]


def _when(value: Any) -> str:
    return value.strftime("%H:%M:%S") if isinstance(value, datetime) else str(value or "")


def facts(state: dict[str, Any], timeline: list[dict[str, Any]]) -> dict[str, Any]:
    """What happened, from the incident's state and timeline: the only input to the postmortem."""
    signal = state.get("signal") or {}
    triage = state.get("triage") or {}
    diagnosis = state.get("diagnosis") or {}
    hyps = diagnosis.get("hypotheses") or []
    plans = state.get("plans") or []
    idx = state.get("plan_index", 0)
    fix = plans[idx] if idx < len(plans) else {}
    events = []
    for e in timeline:
        if e["type"] == "status_transition":
            what = f"{e.get('from')} → {e.get('to')}" + (f" ({e['reason']})" if e.get("reason") else "")
        elif e["type"] == "approval":
            what = f"approval {e.get('status')} by {e.get('by')}"
        elif e["type"] == "undo":
            what = f"undo {e.get('tool')} ({'ok' if e.get('ok') else 'failed'})"
        else:
            what = e["type"]
        events.append(f"{_when(e['at'])} {what}")
    return {
        "service": signal.get("service"),
        "root_service": triage.get("root_service") or signal.get("service"),
        "severity": triage.get("severity") or signal.get("severity"),
        "detected": signal.get("summary"),
        "blast_radius": triage.get("blast_radius") or [],
        "recent_change": triage.get("recent_change"),
        "cause": hyps[0].get("cause") if hyps else None,
        "category": hyps[0].get("category") if hyps else None,
        "evidence": (hyps[0].get("evidence") or [])[:5] if hyps else [],
        "quarantined_evidence": len(diagnosis.get("quarantined") or []),
        "fix": fix.get("title"),
        "actions": [
            {"tool": r.get("tool"), "ok": r.get("ok"), "replayed": r.get("replayed", False)}
            for r in state.get("results") or []
        ],
        "verification": (state.get("verification") or {}).get("reason"),
        "did_not_work": [p.get("title") for p in state.get("tried") or []],
        "outcome": state.get("outcome"),
        "timeline": events[-30:],
    }


def template(f: dict[str, Any]) -> str:
    """The postmortem without a model: every fact in its section."""
    bullet = "\n".join
    timeline = bullet(f"- {e}" for e in f["timeline"]) or "- unknown"
    tried = bullet(f"- {t}" for t in f["did_not_work"]) or "- nothing: the first fix worked"
    evidence = bullet(f"- {e}" for e in f["evidence"]) or "- none recorded"
    change = f" A rollout shortly before: {f['recent_change']}." if f.get("recent_change") else ""
    q = f" {f['quarantined_evidence']} piece(s) of evidence were quarantined." if f["quarantined_evidence"] else ""
    actions = ", ".join(f"{a['tool']} ({'ok' if a['ok'] else 'failed'})" for a in f["actions"]) or "none"
    return f"""## Summary
{f["root_service"]} ({f["severity"]}): {f["detected"] or "anomaly"}. {f["outcome"] or "Resolved."}

## Impact
Services calling {f["root_service"]}: {", ".join(f["blast_radius"]) or "none known"}.

## Timeline
{timeline}

## Root cause
{f["cause"] or "unknown"} ({f["category"] or "unknown"}).{change}{q}
{evidence}

## Resolution
{f["fix"] or "unknown"}: {actions}. Verification: {f["verification"] or "unknown"}.

## What did not work
{tried}

## Follow-ups
- Confirm the cause and fix it at the source so the symptom does not return.
"""


async def _write(ports: Ports, f: dict[str, Any]) -> str | None:
    if ports.llm is None:
        return None
    try:
        llm = ports.llm(temperature=0.2)
        reply = await llm.ainvoke([SystemMessage(content=SYSTEM), HumanMessage(content=json.dumps(f, default=str))])
        text = without_links(str(reply.text).strip())
    except Exception as exc:
        logger.warning("[SCRIBE] no model for the postmortem (%s); template", str(exc)[:160])
        return None
    if len(text.split()) < 20 or "## " not in text:
        return None
    return text


async def postmortem(ports: Ports, state: dict[str, Any]) -> dict[str, Any]:
    from agents.commander import _update_incident

    iid = state["incident_id"]
    f = facts(state, await asyncio.to_thread(_timeline, iid))
    drafted = await _write(ports, f)
    markdown = drafted or template(f)
    summary = f"{f['root_service']}: {f['detected'] or ''} → {f['outcome'] or ''}".strip()
    record = {"summary": summary, "markdown": markdown, "source": "model" if drafted else "template"}
    await asyncio.to_thread(_update_incident, iid, postmortem=record)
    meta = {"incident_id": iid, "service": f["root_service"], "category": f["category"], "effective": True}
    await ports.memory.add("outcome", summary, meta)
    await ports.memory.add("postmortem", f"{summary}\nCause: {f['cause']}\nFix: {f['fix']}", meta)
    return record
