from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(db, monkeypatch) -> Iterator[TestClient]:
    """The FastAPI app on a clean database; rate limits reset so tests don't share a budget."""
    from backend.limiter import limiter
    from backend.main import app

    monkeypatch.setattr("backend.startup.run_migrations", lambda: True)  # pg_engine already migrated
    limiter.reset()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def executor(monkeypatch):
    """Replace the MCP executor: records calls, returns `result` (settable)."""
    calls: list = []
    state = {"result": {"status": "completed", "result": {"ok": True}}, "error": None}

    def fake_execute_single_tool(tool, tool_args):
        calls.append((tool, tool_args))
        if state["error"]:
            raise state["error"]
        return state["result"]

    monkeypatch.setattr("agents.executor.execute_single_tool", fake_execute_single_tool)
    state["calls"] = calls
    return state
