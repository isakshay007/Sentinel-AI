"""App wiring: health, readiness, CORS, dev reset, migrations on startup, small helpers."""

import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from backend import startup
from backend.background import _background_tasks, spawn
from backend.database import SessionLocal
from backend.models import Incident


def test_health(client) -> None:
    assert client.get("/health").json() == {"status": "healthy", "service": "sentinelai"}


def test_ready_when_postgres_up_and_prometheus_healthy(client, monkeypatch) -> None:
    import httpx

    class Prom:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(httpx, "Client", Prom)
    body = client.get("/health/ready").json()
    assert body["status"] == "ready"
    assert body["checks"]["postgres"] == "ok"
    assert body["checks"]["prometheus"] == "ok"
    assert body["checks"]["redis"].startswith("error")  # optional: reported, never fails readiness


def test_not_ready_when_prometheus_unhealthy(client, monkeypatch) -> None:
    import httpx

    class Prom:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            return SimpleNamespace(status_code=503)

    monkeypatch.setattr(httpx, "Client", Prom)
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["prometheus"] == "status 503"


def test_dev_reset_is_not_mounted_by_default(client) -> None:
    assert client.post("/api/dev/reset").status_code == 404


def test_dev_reset_refuses_unless_enabled(db, monkeypatch) -> None:
    from fastapi import HTTPException

    from backend import dev_api

    monkeypatch.setattr(dev_api, "_DEV_ENABLED", False)
    with pytest.raises(HTTPException) as exc:
        dev_api.dev_reset()
    assert exc.value.status_code == 403


def test_dev_reset_wipes_data_when_enabled(db, monkeypatch) -> None:
    from backend import dev_api

    with SessionLocal() as s:
        s.add(Incident(title="t"))
        s.commit()
    monkeypatch.setattr(dev_api, "_DEV_ENABLED", True)
    assert dev_api.dev_reset() == {"status": "database reset complete"}
    with SessionLocal() as s:
        assert s.query(Incident).count() == 0


def test_run_migrations_success_and_failure(monkeypatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stderr="", stdout=""))
    assert startup.run_migrations() is True
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stderr="boom", stdout=""))
    assert startup.run_migrations() is False


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("alembic", 60), OSError("no python")])
def test_run_migrations_handles_errors(monkeypatch, error) -> None:
    def fail(*a, **k):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    assert startup.run_migrations() is False


def test_run_migrations_skips_without_alembic_ini(monkeypatch, tmp_path) -> None:
    fake_file = tmp_path / "backend" / "startup.py"
    monkeypatch.setattr(startup, "__file__", str(fake_file))
    assert startup.run_migrations() is False


@pytest.mark.anyio
async def test_spawn_keeps_task_alive_until_done() -> None:
    done = asyncio.Event()

    async def work() -> None:
        await asyncio.sleep(0)
        done.set()

    task = spawn(work())
    assert task in _background_tasks
    await done.wait()
    await task
    await asyncio.sleep(0)  # done-callbacks run on the next loop iteration
    assert task not in _background_tasks


def test_quick_prompt_sends_system_and_user_messages(monkeypatch) -> None:
    from langchain_core.messages import AIMessage

    from backend import llm

    seen: list = []

    class FakeLLM:
        def invoke(self, messages):
            seen.extend(type(m).__name__ for m in messages)
            return AIMessage(content="restart it")

    monkeypatch.setattr(llm, "get_llm", lambda model: FakeLLM())
    assert llm.quick_prompt("cpu 95%", system="you are an SRE") == "restart it"
    assert seen == ["SystemMessage", "HumanMessage"]


def test_get_llm_builds_groq_client() -> None:
    from backend.llm import get_llm

    assert get_llm("llama-3.1-8b-instant").model_name == "llama-3.1-8b-instant"


def test_lifespan_runs_watcher_restarts_it_after_crash_and_stops_it(db, monkeypatch) -> None:
    import time

    from fastapi.testclient import TestClient

    import agents.watcher_loop
    from backend import main

    calls: list[str] = []

    async def fake_watcher_loop() -> None:
        calls.append("run")
        if len(calls) == 1:
            raise RuntimeError("prometheus unreachable")
        await asyncio.Event().wait()  # runs until cancelled at shutdown

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setenv("WATCHER_ENABLED", "1")
    monkeypatch.setattr("backend.startup.run_migrations", lambda: False)
    monkeypatch.setattr(agents.watcher_loop, "watcher_loop", fake_watcher_loop)
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=no_wait, CancelledError=asyncio.CancelledError))

    with TestClient(main.app):
        deadline = time.monotonic() + 2
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls == ["run", "run"]
    assert not [t for t in _background_tasks if not t.done()]
