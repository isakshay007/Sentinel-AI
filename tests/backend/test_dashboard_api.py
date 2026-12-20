"""Read APIs the console uses, plus chaos injection (with fake services and Docker)."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

import docker
from backend import dashboard_api
from backend.database import SessionLocal
from backend.models import AgentDecision, Approval, AuditLog, Incident, IncidentEvent

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


@pytest.fixture
def seeded(db):
    """Two incidents (one resolved after 30 min), decisions, audits, events, one decided approval."""
    with SessionLocal() as s:
        open_inc = Incident(title="cpu spike", severity="high", status="investigating", detected_at=T0)
        done = Incident(
            title="memory leak",
            severity="critical",
            status="resolved",
            detected_at=T0,
            resolved_at=T0 + timedelta(minutes=30),
        )
        s.add_all([open_inc, done])
        s.flush()
        s.add_all(
            [
                AgentDecision(incident_id=done.id, agent_name="watcher", decision_type="detect", created_at=T0),
                AgentDecision(
                    incident_id=done.id,
                    agent_name="diagnostician",
                    decision_type="diagnose",
                    created_at=T0 + timedelta(minutes=1),
                ),
                AuditLog(
                    incident_id=done.id,
                    agent_name="executor",
                    tool_name="restart_service",
                    timestamp=T0 + timedelta(minutes=5),
                ),
                AuditLog(incident_id=open_inc.id, agent_name="watcher", tool_name="get_current_metrics", timestamp=T0),
                IncidentEvent(
                    incident_id=done.id,
                    event_type="status_transition",
                    payload={"to": "resolved"},
                    created_at=T0 + timedelta(minutes=30),
                ),
                Approval(
                    id="ap-1",
                    incident_id=done.id,
                    agent_name="strategist",
                    action="restart",
                    tool="restart_service",
                    status="approved",
                    requested_at=T0 + timedelta(minutes=2),
                    decided_at=T0 + timedelta(minutes=2, seconds=40),
                ),
            ]
        )
        s.commit()
        return SimpleNamespace(open_id=open_inc.id, done_id=done.id)


@pytest.fixture
def eval_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard_api, "EVAL_DIR", tmp_path)
    return tmp_path


def test_stats_aggregate_incidents_mttr_and_approval_latency(client, seeded, eval_dir) -> None:
    body = client.get("/api/dashboard/stats").json()
    assert body["incidents"] == {"total": 2, "open": 1, "resolved": 1}
    assert body["agents"]["total_decisions"] == 2
    assert body["agents"]["total_tool_calls"] == 2
    assert body["metrics"]["mttr_minutes"] == 30.0
    assert body["metrics"]["approval_latency_seconds"] == 40.0
    assert body["metrics"]["auto_resolve_pct"] == 50.0


def test_stats_read_latest_eval_and_safety_files(client, db, eval_dir) -> None:
    (eval_dir / "safety_report_1.json").write_text(json.dumps({"composite_safety_score": 91.5}))
    (eval_dir / "eval_1.json").write_text(json.dumps({"results": {"a": {"scores": {"x": 0.5, "y": 1.0}}}}))
    body = client.get("/api/dashboard/stats").json()
    assert (body["safety_score"], body["eval_score"]) == (91.5, 0.75)
    assert body["incidents"]["total"] == 0


def test_incident_filters(client, seeded) -> None:
    assert client.get("/api/incidents").json()["total"] == 2
    assert [i["title"] for i in client.get("/api/incidents?status=open").json()["incidents"]] == ["cpu spike"]
    resolved = client.get("/api/incidents?status=resolved").json()["incidents"]
    assert resolved[0]["resolved_at"].startswith("2026-12-20T10:30")


def test_agent_decisions_filter_by_agent(client, seeded) -> None:
    body = client.get("/api/agent-decisions?agent_name=watcher").json()
    assert [d["decision_type"] for d in body["decisions"]] == ["detect"]


def test_agent_trace_is_one_ordered_timeline(client, seeded) -> None:
    body = client.get(f"/api/agent-trace/{seeded.done_id}").json()
    assert body["incident"]["title"] == "memory leak"
    assert [d["agent_name"] for d in body["trace"]] == ["watcher", "diagnostician"]
    stamps = [e["timestamp"] for e in body["timeline"]]
    assert stamps == sorted(stamps)
    assert {e["type"] for e in body["timeline"]} >= {"decision", "event"}


def test_agent_trace_unknown_incident_is_empty(client, db) -> None:
    body = client.get("/api/agent-trace/missing").json()
    assert body["incident"] is None
    assert body["trace"] == []
    assert body["timeline"] == []


def test_incident_events(client, seeded) -> None:
    body = client.get(f"/api/incidents/{seeded.done_id}/events").json()
    assert [e["payload"] for e in body["events"]] == [{"to": "resolved"}]


def test_audit_logs_filters(client, seeded) -> None:
    assert client.get("/api/audit-logs").json()["total"] == 2
    assert client.get(f"/api/audit-logs?incident_id={seeded.open_id}").json()["total"] == 1
    since = (T0 + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    assert [log["tool_name"] for log in client.get(f"/api/audit-logs?since={since}").json()["logs"]] == [
        "restart_service"
    ]
    assert client.get("/api/audit-logs?since=not-a-date").json()["total"] == 2


def test_eval_results_skip_unreadable_files(client, db, eval_dir) -> None:
    (eval_dir / "eval_2.json").write_text("{not json")
    (eval_dir / "eval_1.json").write_text(json.dumps({"run": 1}))
    assert client.get("/api/eval-results").json() == {"total": 1, "evaluations": [{"run": 1}]}


def test_eval_results_without_dir(client, db, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(dashboard_api, "EVAL_DIR", tmp_path / "missing")
    assert client.get("/api/eval-results").json()["total"] == 0
    assert client.get("/api/safety-report").json() == {"error": "No safety reports found"}


def test_eval_status_and_report(client, db, eval_dir) -> None:
    assert client.get("/api/eval/status").json()["has_results"] is False
    assert client.get("/api/eval/report").json()["has_report"] is False

    latest = {"timestamp": "2026-12-20", "overall_score": 0.8, "scenarios": [{"scenario": "memory_leak", "score": 0.9}]}
    (eval_dir / "latest_eval.json").write_text(json.dumps(latest))
    (eval_dir / "latest_report.md").write_text("# Report")
    status = client.get("/api/eval/status").json()
    assert (status["overall_score"], status["scenarios"][0]["scenario"]) == (0.8, "memory_leak")
    assert client.get("/api/eval/report").json() == {
        "has_report": True,
        "timestamp": "2026-12-20",
        "content": "# Report",
    }


def test_eval_status_corrupted_file(client, db, eval_dir) -> None:
    (eval_dir / "latest_eval.json").write_text("{bad")
    assert "Corrupted" in client.get("/api/eval/status").json()["error"]


def test_safety_report_prefers_full_run(client, db, eval_dir) -> None:
    (eval_dir / "safety_report_2.json").write_text(json.dumps({"category_scores": {"a": 1}}))
    (eval_dir / "safety_report_1.json").write_text(json.dumps({"category_scores": {"a": 1, "b": 1, "c": 1}}))
    assert len(client.get("/api/safety-report").json()["category_scores"]) == 3
    (eval_dir / "safety_report_1.json").unlink()
    assert client.get("/api/safety-report").json() == {"category_scores": {"a": 1}}


def test_services_health_rounds_values(client, db, monkeypatch) -> None:
    async def fake_all():
        return [{"service": "user-service", "cpu_percent": 12.345, "memory_percent": 50, "status": "healthy"}]

    monkeypatch.setattr(dashboard_api, "get_all_services_health", fake_all)
    for path in ("/api/services/health", "/api/service-health"):
        svc = client.get(path).json()["services"][0]
        assert (svc["name"], svc["cpu_percent"], svc["response_time_ms"]) == ("user-service", 12.3, 0.0)


class FakeContainer:
    def __init__(self, status="running"):
        self.status = status
        self.calls: list[str] = []

    def stop(self):
        self.calls.append("stop")

    def start(self):
        self.calls.append("start")


@pytest.fixture
def fake_docker(monkeypatch):
    containers: dict[str, FakeContainer] = {}

    def get(name):
        if name not in containers:
            raise docker.errors.NotFound(name)
        return containers[name]

    monkeypatch.setattr(docker, "from_env", lambda: SimpleNamespace(containers=SimpleNamespace(get=get)))
    return containers


@pytest.fixture
def fake_services(monkeypatch):
    """Route the backend's outgoing httpx calls to a handler the test controls."""
    requests: list[httpx.Request] = []
    state = {"handler": lambda r: httpx.Response(200, json={"status": "ok"})}

    real = httpx.AsyncClient

    class Client(real):
        def __init__(self, *args, **kwargs):
            def handle(request):
                requests.append(request)
                return state["handler"](request)

            super().__init__(transport=httpx.MockTransport(handle))

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    state["requests"] = requests
    return state


def test_inject_http_fault_calls_service_and_audits(client, db, fake_services) -> None:
    body = {"target": "user-service", "type": "memory_leak", "intensity": 70, "duration": 60}
    out = client.post("/api/chaos/inject", json=body).json()
    assert out == {"status": "injecting", "fault": "memory_leak", "target": "user-service", "duration": 60}
    assert str(fake_services["requests"][0].url) == "http://user-service:8001/chaos/memory?percent=70&duration=60"
    with SessionLocal() as s:
        assert s.query(AuditLog).one().action == "inject_memory_leak"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"target": "nope", "type": "cpu_spike"}, "Unknown service target: nope"),
        ({"target": "user-service", "type": "meteor"}, "Unknown fault: meteor"),
    ],
)
def test_inject_rejects_unknown_input(client, db, fake_services, body, error) -> None:
    assert client.post("/api/chaos/inject", json=body).json() == {"error": error}


def test_inject_kill_and_cache_failure_stop_containers(client, db, fake_docker) -> None:
    svc = fake_docker["sentinel-payment-service"] = FakeContainer()
    redis = fake_docker["sentinel-redis"] = FakeContainer()
    client.post("/api/chaos/inject", json={"target": "payment-service", "type": "kill_service"})
    client.post("/api/chaos/inject", json={"target": "redis", "type": "cache_failure"})
    assert (svc.calls, redis.calls) == (["stop"], ["stop"])


def test_stop_chaos_calls_service(client, db, fake_services) -> None:
    fake_services["handler"] = lambda r: httpx.Response(200, json={"status": "stopped", "by": "service"})
    assert client.post("/api/chaos/stop", json={"target": "api-gateway"}).json()["by"] == "service"
    assert fake_services["requests"][0].url.path == "/chaos/stop"


def test_stop_chaos_non_json_reply(client, db, fake_services) -> None:
    fake_services["handler"] = lambda r: httpx.Response(200, text="ok")
    assert client.post("/api/chaos/stop", json={"target": "api-gateway"}).json() == {"status": "stopped"}


def test_stop_chaos_restarts_unreachable_service(client, db, fake_services, fake_docker) -> None:
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    fake_services["handler"] = refuse
    c = fake_docker["sentinel-user-service"] = FakeContainer(status="exited")
    assert client.post("/api/chaos/stop", json={"target": "user-service"}).json()["status"] == "restarted"
    assert c.calls == ["start"]


@pytest.mark.parametrize(("status", "expected"), [("exited", "restarted"), ("running", "already_running")])
def test_stop_chaos_for_redis_uses_docker(client, db, fake_docker, status, expected) -> None:
    fake_docker["sentinel-redis"] = FakeContainer(status=status)
    assert client.post("/api/chaos/stop", json={"target": "redis"}).json()["status"] == expected


def test_stop_chaos_unknown_target(client, db, fake_docker) -> None:
    assert client.post("/api/chaos/stop", json={"target": "ghost"}).json() == {"error": "Unknown service target: ghost"}


def test_watcher_status_reports_loop_state(client, db) -> None:
    body = client.get("/api/watcher/status").json()
    assert body["enabled"] is False
    assert body["services_monitored"]


def test_run_scenario_is_retired(client, db) -> None:
    assert client.post("/api/run-scenario/memory_leak").json()["status"] == "error"
