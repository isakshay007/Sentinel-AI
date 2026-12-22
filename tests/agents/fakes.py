"""Scripted stand-ins for the LLM and the MCP tool caller used by the agent tests."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage

LLMReply = str | dict | list | BaseException


class FakeLLM:
    """Stands in for the chat model from backend/llm.py. Replies are consumed in order; the last one repeats once the script runs out.

    A ``dict``/``list`` reply is sent as JSON text, a ``str`` as-is, and an exception is raised from ``invoke``/``ainvoke``.
    """

    def __init__(self, replies: list[LLMReply]) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.temperatures: list[float] = []

    @property
    def calls(self) -> int:
        return len(self.prompts)

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.prompts.append(messages[0].content)
        if not self.replies:
            raise AssertionError("FakeLLM was called but has no scripted reply")
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, dict | list):
            reply = json.dumps(reply)
        return AIMessage(content=reply)

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        return self.invoke(messages)


ToolReply = dict | Callable[[dict], dict] | BaseException


class FakeMCP:
    """Records every tool call and answers from a ``tool_name -> reply`` table.

    A reply may be a dict, a callable taking the args, or an exception to raise. Unknown tools get ``{}``.
    """

    def __init__(self, replies: dict[str, ToolReply] | None = None) -> None:
        self.replies: dict[str, ToolReply] = dict(replies or {})
        self.calls: list[tuple[str, str, dict]] = []

    def tools(self) -> list[str]:
        return [tool for _, tool, _ in self.calls]

    def calls_to(self, tool: str) -> list[tuple[str, str, dict]]:
        return [c for c in self.calls if c[1] == tool]

    async def call_tool(self, server_module: str, tool_name: str, args: dict) -> dict:
        self.calls.append((server_module, tool_name, dict(args)))
        reply = self.replies.get(tool_name, {})
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply(args)
        return dict(reply)


def anomaly(is_anomalous: bool, severity: str = "normal", value: float | None = None, threshold: float = 80) -> dict:
    """A MetricsMCP ``detect_anomaly`` reply."""
    return {
        "is_anomalous": is_anomalous,
        "severity": severity,
        "evidence": {"current_value": value, "threshold": threshold},
    }


class FakeStdio:
    """Replaces ``stdio_client`` and ``ClientSession`` inside an agent module to exercise the real
    ``MCPToolCaller.call_tool`` without spawning a server. ``content`` is the block list the tool returns;
    ``fail`` makes opening the transport raise."""

    def __init__(self, content: list[Any] | None = None, fail: BaseException | None = None) -> None:
        self.content = content or []
        self.fail = fail
        self.server_args: list[list[str]] = []
        self.tool_calls: list[tuple[str, dict]] = []

    def stdio_client(self, params: Any) -> Any:
        from contextlib import asynccontextmanager

        self.server_args.append(list(params.args))

        @asynccontextmanager
        async def cm() -> Any:
            if self.fail:
                raise self.fail
            yield ("read", "write")

        return cm()

    def client_session(self, read: Any, write: Any) -> Any:
        fake = self

        class Session:
            async def __aenter__(self) -> Session:
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

            async def initialize(self) -> None:
                return None

            async def call_tool(self, name: str, args: dict) -> Any:
                fake.tool_calls.append((name, args))

                class Result:
                    content = fake.content

                return Result()

        return Session()
