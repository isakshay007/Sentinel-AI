"""What the agents use to reach the outside world, behind one seam the tests replace.

The Incident Commander hands every node a ``Ports``: MCP tools (telemetry, Kubernetes, GitOps), memory,
the notifier, a clock and the LLM factory. Production ports call Sentinel's own MCP servers and
``backend/llm.py``; the situation tests (tests/situations) pass fakes, so each of the 16 situations runs end to
end against a real Postgres without a cluster, a model or a network.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from langchain_core.messages import BaseMessage
from langchain_core.runnables import Runnable

from agents import tools as registry
from backend import tracing

if TYPE_CHECKING:
    from agents.policy import Policy

logger = logging.getLogger(__name__)

LLMFactory = Callable[..., Runnable[Any, BaseMessage]]


class Tools(Protocol):
    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run one MCP tool. Failures come back as ``{"error": ...}``, never as an exception."""
        ...


class Memory(Protocol):
    async def search(self, text: str, k: int = 3, kind: str | None = None) -> list[dict[str, Any]]: ...

    async def add(self, kind: str, text: str, meta: dict[str, Any]) -> None: ...


class Notifier(Protocol):
    async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]: ...


class Clock(Protocol):
    def now(self) -> datetime: ...

    async def sleep(self, seconds: float) -> None: ...


# --- production ------------------------------------------------------------------------------------------


class Breaker:
    """A circuit breaker for one MCP server: open after ``threshold`` failed calls in a row, closed again after
    one successful call once ``cooldown`` seconds have passed (half-open: a single trial call)."""

    def __init__(self, threshold: int = 3, cooldown: float = 60.0) -> None:
        self.threshold, self.cooldown = threshold, cooldown
        self.failures = 0
        self.opened_at: float | None = None

    def allow(self, now: float) -> bool:
        return self.opened_at is None or now - self.opened_at >= self.cooldown

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self, now: float) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = now  # (re)open; a failed half-open trial starts a new cooldown

    @property
    def state(self) -> str:
        return "open" if self.opened_at is not None else "closed"


class McpTools:
    """Each call starts the tool's MCP server over stdio, as the agents always have (ADR-0002: no network
    hop, the servers run in the backend pod with its Workload Identity).

    Situation 16 (a tool times out or its server fails):
    - every call has a timeout (longer for actions, which wait for their rollout);
    - reads and dry runs are retried with exponential backoff; real actions never are, since one that timed out
      may have happened (the Executor's idempotency key then reports it unknown and a human checks);
    - a server that keeps failing opens its circuit breaker: calls to it fail at once with ``degraded`` set until
      the cooldown has passed, so an incident moves on (or escalates) instead of waiting on a dead dependency.
    Failures come back as ``{"error": ..., "degraded": <server>}``, never as an exception.
    """

    READ_TIMEOUT = 30.0
    ACTION_TIMEOUT = 180.0  # the Kubernetes actions wait up to 120 s for their rollout
    RETRIES = 3  # attempts in all, for reads and dry runs
    BACKOFF = 0.5  # seconds, doubled after each failed attempt
    READS_AT_ONCE = 6  # each is a process of about 90 MB; a cascade of incidents would pass the pod's memory limit

    def __init__(self, sleep: Callable[[float], Any] | None = None, monotonic: Callable[[], float] | None = None):
        import time

        self._sleep = sleep or asyncio.sleep
        self._now = monotonic or time.monotonic
        self.breakers: dict[str, Breaker] = {}
        self._reads = asyncio.Semaphore(self.READS_AT_ONCE)

    def health(self) -> dict[str, str]:
        """Each server's breaker: closed (working) or open (degraded)."""
        return {name.rsplit(".", 1)[-1]: b.state for name, b in self.breakers.items()}

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        server = registry.server(tool)
        if server is None:
            return {"error": f"unknown tool {tool}", "tool": tool}
        with tracing.tool(tool, server.rsplit(".", 1)[-1], args.get("service"), bool(args.get("dry_run"))) as span:
            out = await self._call(tool, server, args)
            if out.get("error"):
                tracing.failed(span, "unavailable" if out.get("degraded") else "tool_error")
            return out

    async def _call(self, tool: str, server: str, args: dict[str, Any]) -> dict[str, Any]:
        breaker = self.breakers.setdefault(server, Breaker())
        name = server.rsplit(".", 1)[-1]
        if not breaker.allow(self._now()):
            return {"error": f"{name} is unavailable (circuit open)", "tool": tool, "degraded": name}
        action = tool in registry.ACTIONS and not args.get("dry_run")
        attempts = 1 if action else self.RETRIES
        timeout = self.ACTION_TIMEOUT if action else self.READ_TIMEOUT
        error = ""
        for attempt in range(attempts):
            if attempt:
                await self._sleep(self.BACKOFF * 2 ** (attempt - 1))
            try:
                async with contextlib.nullcontext() if action else self._reads:  # an action never waits for reads
                    out = await asyncio.wait_for(_call_mcp(server, tool, args), timeout)
            except TimeoutError:
                error = f"{tool} timed out after {timeout:.0f}s"
            except Exception as exc:  # transport failure: the server did not start or broke the protocol
                error = str(exc) or type(exc).__name__
            else:
                breaker.success()
                return out
            logger.warning("[TOOLS] %s attempt %d/%d failed: %s", tool, attempt + 1, attempts, error[:160])
            breaker.failure(self._now())
            if not breaker.allow(self._now()):
                break
        return {"error": error, "tool": tool, "degraded": name}


async def _call_mcp(server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    async with stdio_client(registry.server_params(server)) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool(tool, args)
        block = result.content[0] if result.content else None
        text = block.text if isinstance(block, TextContent) else ""
        out = json.loads(text) if text else {}
        return out if isinstance(out, dict) else {"result": out}


class NoMemory:
    """Remembers nothing: for runs without a database."""

    async def search(self, text: str, k: int = 3, kind: str | None = None) -> list[dict[str, Any]]:
        return []

    async def add(self, kind: str, text: str, meta: dict[str, Any]) -> None:
        return None


SLACK_API = "https://slack.com/api/chat.postMessage"


def slack_blocks(text: str, kind: str, approval_id: str | None = None, console: str = "") -> list[dict[str, Any]]:
    """A Slack message: the text, and on an approval request the Approve and Reject buttons (backend/slack.py)."""
    blocks: list[dict[str, Any]] = [{"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}]
    if kind == "approval" and approval_id:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "approve",
                        "value": approval_id,
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve"},
                    },
                    {
                        "type": "button",
                        "action_id": "reject",
                        "value": approval_id,
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Reject"},
                    },
                ],
            }
        )
    if console:
        link = {"type": "mrkdwn", "text": f"<{console.rstrip('/')}|Open the Sentinel console>"}
        blocks.append({"type": "context", "elements": [link]})
    return blocks


class EventNotifier:
    """Records each notification on the incident's timeline (``incident_events``); the console shows them.

    With ``SLACK_BOT_TOKEN`` and ``SLACK_CHANNEL`` set it also posts to Slack (Web API ``chat.postMessage``): the
    first message of an incident starts a thread and the rest reply in it. A Slack failure is recorded on the
    event (``delivered: false`` with the error), never raised.
    """

    def __init__(self, token: str | None = None, channel: str | None = None, console: str | None = None) -> None:
        import os

        self.token = token if token is not None else os.getenv("SLACK_BOT_TOKEN", "")
        self.channel = channel if channel is not None else os.getenv("SLACK_CHANNEL", "")
        self.console = console if console is not None else os.getenv("SENTINEL_CONSOLE_URL", "")

    async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
        from backend.incident_service import emit_incident_event

        payload: dict[str, Any] = {"kind": kind, "text": text, "delivered": False, **extra}
        if self.token and self.channel:
            payload.update(await self._slack(incident_id, text, kind, extra.get("approval_id")))
        await asyncio.to_thread(emit_incident_event, incident_id, "notification", payload)
        return payload

    async def _slack(self, incident_id: str, text: str, kind: str, approval_id: str | None) -> dict[str, Any]:
        import httpx

        thread = await asyncio.to_thread(_slack_thread, incident_id)
        body: dict[str, Any] = {
            "channel": self.channel,
            "text": text[:2900],
            "blocks": slack_blocks(text, kind, approval_id, self.console),
        }
        if thread:
            body["thread_ts"] = thread
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                r = await http.post(SLACK_API, json=body, headers={"Authorization": f"Bearer {self.token}"})
            out = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            return {"delivered": False, "slack_error": str(exc)[:200]}
        if not out.get("ok"):
            return {"delivered": False, "slack_error": str(out.get("error"))[:200]}
        if not thread and out.get("ts"):
            await asyncio.to_thread(_save_slack_thread, incident_id, str(out["ts"]))
        return {"delivered": True, "slack_ts": out.get("ts")}


def _slack_thread(incident_id: str) -> str | None:
    from backend.database import SessionLocal
    from backend.models import Incident

    with SessionLocal() as db:
        inc = db.get(Incident, incident_id)
        return (inc.metadata_ or {}).get("slack_thread") if inc else None


def _save_slack_thread(incident_id: str, ts: str) -> None:
    from backend.database import SessionLocal
    from backend.models import Incident

    with SessionLocal() as db:
        inc = db.get(Incident, incident_id, with_for_update=True)
        if inc is not None:
            inc.metadata_ = {**(inc.metadata_ or {}), "slack_thread": ts}
            db.commit()


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _pg_memory() -> Memory:
    from agents.memory import PgMemory

    return PgMemory()


def _llm(temperature: float = 0.1, json_only: bool = False) -> Runnable[Any, BaseMessage]:
    from backend.llm import get_llm

    return get_llm(temperature=temperature, json_only=json_only)


@dataclass
class Ports:
    tools: Tools = field(default_factory=McpTools)
    memory: Memory = field(default_factory=lambda: _pg_memory())
    notifier: Notifier = field(default_factory=EventNotifier)
    clock: Clock = field(default_factory=SystemClock)
    llm: LLMFactory | None = _llm  # None: rules only
    policy: Policy | None = None  # None: policy/policy.toml


def production() -> Ports:
    return Ports()
