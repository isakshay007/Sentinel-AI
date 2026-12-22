"""What the agents use to reach the outside world, behind one seam the tests replace.

The Incident Commander hands every node a ``Ports``: MCP tools (telemetry, Kubernetes, GitOps), memory,
the notifier, a clock and the LLM factory. Production ports call Sentinel's own MCP servers and
``backend/llm.py``; the situation tests (tests/situations) pass fakes, so each of the 16 situations runs end to
end against a real Postgres without a cluster, a model or a network.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from langchain_core.messages import BaseMessage
from langchain_core.runnables import Runnable

from agents import tools as registry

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


class McpTools:
    """Each call starts the tool's MCP server over stdio, as the agents always have (ADR-0002: no network
    hop, the servers run in the backend pod with its Workload Identity)."""

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        server = registry.server(tool)
        if server is None:
            return {"error": f"unknown tool {tool}", "tool": tool}
        try:
            return await _call_mcp(server, tool, args)
        except Exception as exc:  # transport failure: the caller decides what it means
            return {"error": str(exc) or type(exc).__name__, "tool": tool}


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


class EventNotifier:
    """Records each notification on the incident's timeline (``incident_events``); the console shows them."""

    async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
        from backend.incident_service import emit_incident_event

        payload = {"kind": kind, "text": text, "delivered": False, **extra}
        await asyncio.to_thread(emit_incident_event, incident_id, "notification", payload)
        return payload


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def _pg_memory() -> Memory:
    from agents.memory import PgMemory

    return PgMemory()


def _llm(temperature: float = 0.1) -> Runnable[Any, BaseMessage]:
    from backend.llm import get_llm

    return get_llm(temperature=temperature)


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
