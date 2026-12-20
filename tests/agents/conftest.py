"""Fixtures for the agent tests: a scripted LLM and a scripted MCP tool caller.

No test in this package talks to Groq, an MCP subprocess, Docker, Prometheus or Redis. Each agent module
builds its LLM through ``get_groq_llm`` and calls tools through its own ``MCPToolCaller.call_tool``; the
fixtures below replace both per module.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from types import ModuleType

import pytest

from tests.agents.fakes import FakeLLM, FakeMCP, LLMReply, ToolReply


def _import_agents_without_dotenv_leak() -> None:
    """watcher/diagnostician/strategist call ``load_dotenv()`` at import time, which copies the developer's
    ``.env`` (e.g. SENTINEL_DEV_MODE=1, real service URLs) into ``os.environ`` for the rest of the session and
    changes how other test packages see the app. Import them once here and undo that side effect."""
    before = dict(os.environ)
    import agents.diagnostician
    import agents.strategist
    import agents.watcher  # noqa: F401

    for key in set(os.environ) - set(before):
        del os.environ[key]
    os.environ.update(before)


_import_agents_without_dotenv_leak()


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeLLM]:
    """``fake_llm(module, *replies)`` patches ``module.get_groq_llm`` and returns the fake."""

    def install(module: ModuleType, *replies: LLMReply) -> FakeLLM:
        llm = FakeLLM(list(replies))

        def factory(temperature: float = 0.1) -> FakeLLM:
            llm.temperatures.append(temperature)
            return llm

        monkeypatch.setattr(module, "get_groq_llm", factory)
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
