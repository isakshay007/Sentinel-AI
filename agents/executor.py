"""Executor: applies a plan's actions, each exactly once.

Every action gets an idempotency key from the Commander (incident, run, attempt, plan, position). The key is
written to ``executed_actions`` *before* the tool runs and the result after, so an incident resumed after a
crash finds the key and does not run the action again (situation 15). An action whose result never got
written is reported as failed, not retried: the Commander escalates rather than risk running it twice.

Before any action of a plan runs, ``preflight`` dry-runs each one that has not run yet (the Kubernetes API's
server-side dry run, the GitOps server's access check): a plan that would fail halfway is not started.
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
    """Write actions started since ``since``, per service: what the Policy Guard's rate limits count. Undoing a
    fix that did not work puts things back, so it does not count."""
    since = since.astimezone(UTC).replace(tzinfo=None) if since.tzinfo else since  # stored as naive UTC
    db = SessionLocal()
    try:
        rows = (
            db.query(ExecutedAction)
            .filter(
                ExecutedAction.started_at >= since,
                ExecutedAction.tool.in_(registry.REMEDIATIONS),
                ~ExecutedAction.key.endswith("/undo"),
            )
            .all()
        )
        out: dict[str, int] = {}
        for r in rows:
            svc = str((r.args or {}).get("service", ""))
            out[svc] = out.get(svc, 0) + 1
        return out
    finally:
        db.close()


def changed(incident_id: str, service: str) -> bool:
    """Whether the incident ran an action that changes the service, whatever came of it."""
    db = SessionLocal()
    try:
        rows = (
            db.query(ExecutedAction)
            .filter(ExecutedAction.incident_id == incident_id, ExecutedAction.tool.in_(registry.REMEDIATIONS))
            .all()
        )
        return any((r.args or {}).get("service") == service for r in rows)
    finally:
        db.close()


def _recorded(keys: list[str]) -> set[str]:
    db = SessionLocal()
    try:
        return {r.key for r in db.query(ExecutedAction).filter(ExecutedAction.key.in_(keys)).all()}
    finally:
        db.close()


async def preflight(actions: list[tuple[str, Action]], ports: Ports) -> str | None:
    """Dry-run each (key, action) not yet recorded. The first problem, or None when every one would run."""
    done = await asyncio.to_thread(_recorded, [k for k, _ in actions])
    for key, action in actions:
        if key in done:
            continue  # ran before a restart: run() replays its result
        if action.tool not in registry.ACTIONS:
            return f"{action.tool} is not an action Sentinel may take"
        out = await ports.tools.call(action.tool, {**action.args, "dry_run": True})
        if failed(out) or out.get("status") == "refused":
            return f"dry run of {action.tool} failed: {str(out.get('error') or out)[:200]}"
    return None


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
        args = {**action.args, "incident_id": incident_id} if action.tool == "open_rollback_pr" else action.args
        out = await ports.tools.call(action.tool, args)
    ok = not failed(out) and out.get("status") != "refused"
    await asyncio.to_thread(_finish, key, incident_id, action, ok, out)
    logger.info("[EXECUTOR] %s %s ok=%s", action.tool, action.args.get("service", ""), ok)
    return ActionResult(tool=action.tool, args=action.args, ok=ok, output=out, key=key)
