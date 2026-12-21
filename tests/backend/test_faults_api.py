"""Console fault injection (dev only): catalog, context checks, background inject/recover with an audit record."""

import asyncio
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import faults_api
from backend.database import SessionLocal
from backend.limiter import limiter
from backend.models import AuditLog
from faults import catalog


@pytest.fixture
def jobs(monkeypatch) -> list:
    """Background jobs are collected here instead of spawned, so tests run them when they choose."""
    started: list = []
    monkeypatch.setattr(faults_api, "spawn", started.append)
    return started


@pytest.fixture
def api(db, jobs, monkeypatch) -> Iterator[TestClient]:
    monkeypatch.setenv("SENTINEL_FAULT_CONTEXT", "gke_test")
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(faults_api.router)
    limiter.reset()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def runner(monkeypatch) -> list:
    calls: list = []
    monkeypatch.setattr(faults_api.runner, "inject", lambda f, k: calls.append(("inject", f.id, k.context)))
    monkeypatch.setattr(faults_api.runner, "recover", lambda f, k: calls.append(("recover", f.id, k.context)))
    return calls


def audits() -> list[AuditLog]:
    with SessionLocal() as s:
        return s.query(AuditLog).all()


def test_catalog_lists_every_fault(api) -> None:
    body = api.get("/api/faults").json()
    assert body["context"] == "gke_test"
    assert [f["id"] for f in body["faults"]] == [f.id for f in catalog.FAULTS]
    bad = next(f for f in body["faults"] if f["id"] == "bad-deploy-checkout")
    assert (bad["mechanism"], bad["target"], bad["slos"]) == ("rollout", "checkout", ["S3"])


def test_inject_runs_in_background_and_audits(api, jobs, runner) -> None:
    resp = api.post("/api/faults/payment-down/inject")
    assert resp.status_code == 202
    assert resp.json() == {"status": "injecting", "fault": "payment-down", "target": "payment", "mechanism": "chaos"}
    assert runner == []  # not yet: it runs in the background

    asyncio.run(jobs.pop())
    assert runner == [("inject", "payment-down", "gke_test")]
    (audit,) = audits()
    assert (audit.agent_name, audit.action, audit.tool_name) == (
        "chaos_injector",
        "inject_payment-down",
        "faults/chaos",
    )
    assert audit.output_data == {"status": "done"}
    assert audit.input_data["context"] == "gke_test"


def test_recover(api, jobs, runner) -> None:
    assert api.post("/api/faults/bad-deploy-checkout/recover").json()["status"] == "recovering"
    asyncio.run(jobs.pop())
    assert runner == [("recover", "bad-deploy-checkout", "gke_test")]


def test_failed_injection_is_audited_as_failed(api, jobs, monkeypatch) -> None:
    def boom(fault, kubectl):
        raise RuntimeError("chaos-mesh webhook not ready")

    monkeypatch.setattr(faults_api.runner, "inject", boom)
    api.post("/api/faults/frontend-cpu/inject")
    asyncio.run(jobs.pop())
    (audit,) = audits()
    assert audit.output_data == {"status": "failed", "error": "chaos-mesh webhook not ready"}


def test_unknown_fault_is_404(api, jobs) -> None:
    resp = api.post("/api/faults/meteor/inject")
    assert resp.status_code == 404
    assert "unknown fault" in resp.json()["detail"]
    assert jobs == []


def test_without_a_context_nothing_runs(api, jobs, monkeypatch) -> None:
    monkeypatch.delenv("SENTINEL_FAULT_CONTEXT")
    resp = api.post("/api/faults/payment-down/inject")
    assert resp.status_code == 503
    assert "SENTINEL_FAULT_CONTEXT" in resp.json()["detail"]
    assert jobs == []
    assert api.get("/api/faults").json()["context"] is None


def test_active_faults(api, monkeypatch) -> None:
    monkeypatch.setattr(faults_api.runner, "active", lambda k: ["podchaos/payment-down"])
    assert api.get("/api/faults/active").json() == {"active": ["podchaos/payment-down"]}


def test_active_faults_reports_kubectl_failure(api, monkeypatch) -> None:
    def boom(k):
        raise RuntimeError("context not found")

    monkeypatch.setattr(faults_api.runner, "active", boom)
    resp = api.get("/api/faults/active")
    assert resp.status_code == 502
    assert "context not found" in resp.json()["detail"]
