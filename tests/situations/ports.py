"""Fake ports for the situation tests: a scripted cluster and telemetry, memory, notifier and clock.

``FakeTools`` answers every MCP tool from a table. By default the cluster is one healthy replica with two
revisions, metrics are healthy, and every action succeeds; a test overrides what its situation needs.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.messages import AIMessage

from agents.ports import Ports

Reply = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]] | BaseException | list[Any]

HEALTHY = {
    "service": "cart",
    "health_status": "healthy",
    "up": 1,
    "metrics": {"cpu_percent": 10.0, "memory_percent": 30.0, "response_time_ms": 20.0, "error_rate": 0.0},
}


def metrics(**values: Any) -> dict[str, Any]:
    """A get_current_metrics reply: healthy except for ``values``."""
    up = values.pop("up", 1)
    status = values.pop("health_status", "critical" if values or up == 0 else "healthy")
    return {**HEALTHY, "up": up, "health_status": status, "metrics": {**HEALTHY["metrics"], **values}}


BROKEN = {
    "service": "cart",
    "health_status": "critical",
    "up": 1,
    "metrics": {"cpu_percent": 97.0, "memory_percent": 95.0, "response_time_ms": 900.0, "error_rate": 0.3},
}


class FakeTools:
    def __init__(self, replies: dict[str, Reply] | None = None) -> None:
        self.replies: dict[str, Reply] = {
            "get_workload_status": {"replicas": {"desired": 1, "ready": 1, "available": 1}, "pods": []},
            "get_rollout_history": {"current_revision": 2, "recent_deploy": False, "revisions": [{}, {}]},
            # broken until something is changed, healthy after: override for other stories
            "get_current_metrics": lambda _args: metrics() if self.writes() else BROKEN,
            "get_on_call_engineer": {"name": "Riley (on call)"},
            "get_service_graph": {"source": "static", "graph": {}},
        }
        self.replies.update(replies or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(args)))
        if args.get("dry_run"):  # a dry run changes nothing: "<tool>:dry_run" scripts its answer
            reply = self.replies.get(f"{tool}:dry_run", {"status": "dry_run_ok", "tool": tool})
        else:
            reply = self.replies.get(tool, {"status": "completed", "tool": tool})
        if isinstance(reply, list):  # a script: one reply per call, the last one repeats
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply(args)
        return dict(reply)

    def called(self, tool: str) -> list[dict[str, Any]]:
        """The arguments of each real call of ``tool`` (dry runs left out)."""
        return [args for t, args in self.calls if t == tool and not args.get("dry_run")]

    def writes(self) -> list[str]:
        """Actions that ran for real, in order (not dry runs)."""
        from agents.tools import ACTIONS

        return [t for t, a in self.calls if t in ACTIONS and not a.get("dry_run")]

    def dry_runs(self) -> list[str]:
        return [t for t, a in self.calls if a.get("dry_run")]


class FakeMemory:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items = list(items or [])

    async def search(self, text: str, k: int = 3, kind: str | None = None) -> list[dict[str, Any]]:
        return [i for i in self.items if kind is None or i.get("kind") == kind][:k]

    async def add(self, kind: str, text: str, meta: dict[str, Any]) -> None:
        self.items.append({"kind": kind, "text": text, **meta})


class FakeNotifier:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def post(self, incident_id: str, text: str, kind: str = "update", **extra: Any) -> dict[str, Any]:
        self.posts.append({"incident_id": incident_id, "text": text, "kind": kind, **extra})
        return {"delivered": False}

    def kinds(self) -> list[str]:
        return [p["kind"] for p in self.posts]


class FakeClock:
    def __init__(self, now: datetime | None = None) -> None:
        self.t = now or datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += timedelta(seconds=seconds)


class FakeModel:
    """A chat model: replies in order (dict/list as JSON, exceptions raised), the last one repeating."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def ainvoke(self, messages: Any, *args: Any, **kwargs: Any) -> AIMessage:
        self.prompts.append(str(messages[-1].content if isinstance(messages, list) else messages))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return AIMessage(content=json.dumps(reply) if isinstance(reply, dict | list) else reply)

    def invoke(self, messages: Any, *args: Any, **kwargs: Any) -> AIMessage:
        raise AssertionError("agents call the model asynchronously")


def fake_ports(tools: FakeTools | None = None, model: FakeModel | None = None, **kw: Any) -> Ports:
    return Ports(
        tools=tools or FakeTools(),
        memory=kw.get("memory") or FakeMemory(),
        notifier=kw.get("notifier") or FakeNotifier(),
        clock=kw.get("clock") or FakeClock(),
        llm=(lambda temperature=0.1, json_only=False: model) if model else None,
    )
