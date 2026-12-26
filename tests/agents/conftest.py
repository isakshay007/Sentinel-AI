"""Fixtures for the agent tests: a scripted LLM and a scripted MCP tool caller.

No test in this package talks to Vertex AI, an MCP subprocess, Docker, Prometheus or Redis. Each agent module
builds its LLM through ``get_llm`` (backend/llm.py) and calls tools through its own ``MCPToolCaller.call_tool``; the
fixtures below replace both per module.
"""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType

import pytest

from tests.agents.fakes import FakeLLM, FakeMCP, LLMReply, ToolReply


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeLLM]:
    """``fake_llm(module, *replies)`` patches ``module.get_llm`` and returns the fake."""

    def install(module: ModuleType, *replies: LLMReply) -> FakeLLM:
        llm = FakeLLM(list(replies))

        def factory(temperature: float = 0.1, json_only: bool = False) -> FakeLLM:
            llm.temperatures.append(temperature)
            return llm

        monkeypatch.setattr(module, "get_llm", factory)
        return llm

    return install


@pytest.fixture
def fake_mcp(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeMCP]:
    """``fake_mcp(module, {tool: reply})`` patches ``module.MCPToolCaller.call_tool`` and returns the fake."""

    def install(module: ModuleType, replies: dict[str, ToolReply] | None = None) -> FakeMCP:
        mcp = FakeMCP(replies)
        monkeypatch.setattr(module.MCPToolCaller, "call_tool", staticmethod(mcp.call_tool))
        return mcp

    return install
