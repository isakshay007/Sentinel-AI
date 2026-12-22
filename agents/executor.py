"""Executor: applies a plan's actions, each exactly once.

Every action gets an idempotency key from the Commander (incident, run, attempt, plan, position). The key is
written to ``executed_actions`` *before* the tool runs and the result after, so an incident resumed after a
crash finds the key and does not run the action again (situation 15). An action whose result never got
written is reported as failed, not retried: the Commander escalates rather than risk running it twice.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from agents import tools as registry
from agents.ports import Ports
from agents.schemas import Action, ActionResult
from backend.database import SessionLocal
from backend.models import AuditLog, ExecutedAction

logger = logging.getLogger(__name__)


def failed(out: dict[str, Any]) -> bool:
    """MCP tools report failure as ``{"error": ...}`` or ``status: failed``; transport errors look the same."""
    return bool(out.get("error")) or out.get("status") == "failed"


def _claim(key: str, incident_id: str, action: Action, now: datetime) -> ExecutedAction | None:
    """Record the key. Returns the earlier record if the key was already there."""
    db = SessionLocal()
    try:
        existing = db.get(ExecutedAction, key)
        if existing is not None:
            db.expunge(existing)
            return existing
        db.add(ExecutedAction(key=key, incident_id=incident_id, tool=action.tool, args=action.args, started_at=now))
        try:
            db.commit()
        except IntegrityError:  # another runner claimed it between the read and the write
            db.rollback()
            row = db.get(ExecutedAction, key)
            if row is not None:
                db.expunge(row)
            return row
        return None
    finally:
        db.close()


def _finish(key: str, incident_id: str, action: Action, ok: bool, out: dict[str, Any]) -> None:
    db = SessionLocal()
    try:
        row = db.get(ExecutedAction, key)
        if row is not None:
            row.status = "done" if ok else "failed"
            row.result = out
            row.finished_at = datetime.now(UTC)
        server = (registry.server(action.tool) or "unknown").rsplit(".", 1)[-1]
        db.add(
            AuditLog(
                incident_id=incident_id,
                agent_name="executor",
                action="mcp_tool_call",
                mcp_server=server,
                tool_name=action.tool,
                input_data={**action.args, "idempotency_key": key},
                output_data={"ok": ok, "summary": str(out)[:500]},
            )
        )
        db.commit()
    finally:
        db.close()


def recent_writes(since: datetime) -> dict[str, int]:
    """Write actions started since ``since``, per service: what the Policy Guard's rate limits count."""
    since = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since  # stored as naive UTC
    db = SessionLocal()
    try:
        rows = (
            db.query(ExecutedAction)
            .filter(ExecutedAction.started_at >= since, ExecutedAction.tool.in_(registry.REMEDIATIONS))
            .all()
        )
        out: dict[str, int] = {}
        for r in rows:
            svc = str((r.args or {}).get("service", ""))
            out[svc] = out.get(svc, 0) + 1
        return out
    finally:
        db.close()


async def run(action: Action, key: str, incident_id: str, ports: Ports) -> ActionResult:
    """Run one action under its idempotency key."""
    earlier = await asyncio.to_thread(_claim, key, incident_id, action, ports.clock.now())
    if earlier is not None:
        if earlier.status == "started":
            lost = {"error": "interrupted before its result was recorded; not run again", "key": key}
            logger.warning("[EXECUTOR] %s %s has no recorded result; not running it twice", action.tool, key)
            return ActionResult(tool=action.tool, args=action.args, ok=False, output=lost, key=key, replayed=True)
        logger.info("[EXECUTOR] %s %s already ran; reusing its result", action.tool, key)
        return ActionResult(
            tool=action.tool,
            args=action.args,
            ok=earlier.status == "done",
            output=earlier.result or {},
            key=key,
            replayed=True,
        )
    if registry.tier(action.tool) is None:
        out: dict[str, Any] = {"error": f"{action.tool} is not in the tool registry; refused"}
    else:
        out = await ports.tools.call(action.tool, action.args)
    ok = not failed(out)
    await asyncio.to_thread(_finish, key, incident_id, action, ok, out)
    logger.info("[EXECUTOR] %s %s ok=%s", action.tool, action.args.get("service", ""), ok)
    return ActionResult(tool=action.tool, args=action.args, ok=ok, output=out, key=key)
