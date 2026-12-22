"""Slack approvals: the Approve and Reject buttons on the Scribe's approval message (agents/scribe.py).

Slack posts each click to ``POST /api/slack/interactions`` as a form with one ``payload`` field. The request is
trusted only if its signature checks out: ``v0=`` + HMAC-SHA256 of ``v0:<timestamp>:<raw body>`` under the app's
signing secret (``SLACK_SIGNING_SECRET``), with a timestamp less than five minutes old (no replays). A valid click
goes through the same ``decide`` as the console's buttons, so a plan is approved once whichever is first.

Slack has to reach this endpoint from the internet. On GKE the backend sits behind Identity-Aware Proxy, which
turns Slack away; there the console approves, and Slack buttons need the path exposed without IAP (the signature
is then the only check). Locally, a tunnel to the backend works.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request

from backend.limiter import limiter

router = APIRouter(prefix="/api/slack", tags=["slack"])
logger = logging.getLogger(__name__)

MAX_AGE = 300  # seconds
ACTIONS = {"approve": True, "reject": False}


def signature(secret: str, timestamp: str, body: bytes) -> str:
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


def verified(secret: str, timestamp: str | None, sig: str | None, body: bytes, now: float | None = None) -> bool:
    if not secret or not timestamp or not sig:
        return False
    try:
        age = abs((now if now is not None else time.time()) - int(timestamp))
    except ValueError:
        return False
    return age <= MAX_AGE and hmac.compare_digest(signature(secret, timestamp, body), sig)


def _click(payload: dict[str, Any]) -> tuple[str, bool, str]:
    """(approval id, approved, who) from a block_actions payload."""
    if payload.get("type") != "block_actions" or not payload.get("actions"):
        raise HTTPException(status_code=400, detail="not a button click")
    action = payload["actions"][0]
    if action.get("action_id") not in ACTIONS or not action.get("value"):
        raise HTTPException(status_code=400, detail=f"unknown action {action.get('action_id')!r}")
    user = payload.get("user") or {}
    who = f"slack:{user.get('username') or user.get('name') or user.get('id') or 'unknown'}"
    return str(action["value"]), ACTIONS[action["action_id"]], who


@router.post("/interactions")
@limiter.limit("60/minute")
async def interactions(request: Request) -> dict[str, Any]:
    body = await request.body()
    secret = os.getenv("SLACK_SIGNING_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Slack is not configured (SLACK_SIGNING_SECRET)")
    ts, sig = request.headers.get("X-Slack-Request-Timestamp"), request.headers.get("X-Slack-Signature")
    if not verified(secret, ts, sig, body):
        logger.warning("[SLACK] interaction with a bad or stale signature refused")
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload = json.loads(parse_qs(body.decode())["payload"][0])
    except (KeyError, IndexError, ValueError):
        raise HTTPException(status_code=400, detail="no payload") from None
    approval_id, approved, who = _click(payload)

    from backend.approval import decide

    reason = "approved in Slack" if approved else "rejected in Slack"
    try:
        req = await decide(approval_id, approved, who, reason)
    except HTTPException as e:
        if e.status_code == 400:  # already decided, in the console or by another click
            return {"text": f"Already decided: {e.detail}", "replace_original": False}
        raise
    verb = "Approved" if approved else "Rejected"
    return {"text": f"{verb} by {who.removeprefix('slack:')}: {req.action}", "replace_original": False}
