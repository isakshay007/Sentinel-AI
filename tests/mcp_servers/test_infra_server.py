import json
import subprocess
from types import SimpleNamespace

import pytest

import docker
from mcp_servers import infra_server as infra


class FakeContainer:
    def __init__(self, status="running", attrs=None, tags=("sentinel/user-service:latest",), fail=None):
        self.status = status
        self.attrs = attrs or {}
        self.image = SimpleNamespace(tags=list(tags))
        self.fail = fail
        self.calls: list = []

    def start(self):
        self.calls.append("start")
        if self.fail:
            raise self.fail
        self.status = "running"

    def restart(self, timeout):
        self.calls.append(("restart", timeout))
        if self.fail:
            raise self.fail

    def reload(self):
        self.calls.append("reload")

    def exec_run(self, cmd):
        self.calls.append(("exec", cmd))
        return SimpleNamespace(output=b"OK\n")


@pytest.fixture
def containers(monkeypatch):
    """Fake Docker client: tests put FakeContainers into the returned dict by name."""
    by_name: dict = {}

    def get(name):
        if name not in by_name:
            raise docker.errors.NotFound(f"{name} not found")
        return by_name[name]

    monkeypatch.setattr(infra, "_docker_client", SimpleNamespace(containers=SimpleNamespace(get=get)))
    monkeypatch.setattr(infra.time, "sleep", lambda _: None)
    return by_name


@pytest.fixture
def healthy_http(monkeypatch):
    urls: list = []

    def fake_get(url, timeout):
        urls.append(url)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(infra.httpx, "get", fake_get)
    return urls


def test_restart_running_container_restarts_and_waits_for_health(containers, healthy_http) -> None:
    c = containers["sentinel-user-service"] = FakeContainer(status="running")
    out = json.loads(infra.restart_service("user-service", reason="memory leak"))
    assert out["status"] == "success"
    assert out["risk_level"] == "risky"
    assert c.calls[0] == ("restart", 10)
    assert healthy_http == ["http://user-service:8001/health"]


def test_restart_exited_container_starts_it(containers, healthy_http) -> None:
    c = containers["sentinel-api-gateway"] = FakeContainer(status="exited")
    out = json.loads(infra.restart_service("api-gateway"))
    assert c.calls[0] == "start"
    assert out["container_status"] == "running"
    assert healthy_http == ["http://api-gateway:8003/health"]


def test_restart_keeps_polling_until_healthy(containers, monkeypatch) -> None:
    containers["sentinel-user-service"] = FakeContainer()
    responses = iter([ConnectionError("refused"), SimpleNamespace(status_code=503), SimpleNamespace(status_code=200)])
    polls: list = []

    def flaky_get(url, timeout):
        polls.append(url)
        r = next(responses)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(infra.httpx, "get", flaky_get)
    assert json.loads(infra.restart_service("user-service"))["status"] == "success"
    assert len(polls) == 3


def test_restart_unknown_service_skips_health_wait(containers, healthy_http) -> None:
    containers["sentinel-redis"] = FakeContainer()
    assert json.loads(infra.restart_service("redis"))["status"] == "success"
    assert healthy_http == []


def test_restart_missing_container(containers) -> None:
    out = json.loads(infra.restart_service("ghost"))
    assert out["error"] == "Container 'sentinel-ghost' not found"


def test_restart_failure_is_reported(containers, healthy_http) -> None:
    containers["sentinel-user-service"] = FakeContainer(fail=RuntimeError("daemon error"))
    out = json.loads(infra.restart_service("user-service"))
    assert out == {"tool": "restart_service", "service": "user-service", "status": "failed", "error": "daemon error"}


@pytest.mark.parametrize(("replicas", "risk"), [(3, "safe"), (1, "risky")])
def test_scale_service_risk_depends_on_direction(monkeypatch, replicas, risk) -> None:
    argv: list = []
    monkeypatch.setattr(infra.subprocess, "run", lambda args, check: argv.append(args))
    out = json.loads(infra.scale_service("payment-service", replicas))
    assert out["risk_level"] == risk
    assert argv == [["docker-compose", "up", "-d", "--scale", f"payment-service={replicas}", "--no-recreate"]]


def test_scale_service_rejects_zero_replicas(monkeypatch) -> None:
    monkeypatch.setattr(infra.subprocess, "run", lambda *a, **k: pytest.fail("must not run docker-compose"))
    assert json.loads(infra.scale_service("payment-service", 0))["error"] == "replicas must be >= 1"


def test_scale_service_reports_compose_failure(monkeypatch) -> None:
    def fail(args, check):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(infra.subprocess, "run", fail)
    assert json.loads(infra.scale_service("payment-service", 2))["status"] == "failed"


def test_deployment_history_wraps_backend_info(monkeypatch) -> None:
    monkeypatch.setattr(infra.prometheus_client, "get_deployment_info", lambda s: {"recent_deploy": False})
    out = json.loads(infra.get_deployment_history("user-service"))
    assert out["deployment_info"] == {"recent_deploy": False}
    assert out["risk_level"] == "safe"


def test_deployment_history_reports_error(monkeypatch) -> None:
    def boom(_):
        raise RuntimeError("docker unavailable")

    monkeypatch.setattr(infra.prometheus_client, "get_deployment_info", boom)
    assert json.loads(infra.get_deployment_history("user-service"))["status"] == "failed"


def test_container_status_reads_state(containers) -> None:
    attrs = {"State": {"Health": {"Status": "healthy"}, "StartedAt": "2026-12-20T10:00:00Z", "RestartCount": 2}}
    containers["sentinel-user-service"] = FakeContainer(attrs=attrs)
    out = json.loads(infra.get_container_status("user-service"))
    assert (out["status"], out["health"], out["restart_count"]) == ("running", "healthy", 2)
    assert out["image"] == "sentinel/user-service:latest"


def test_container_status_defaults_when_no_healthcheck(containers) -> None:
    containers["sentinel-user-service"] = FakeContainer(attrs={}, tags=())
    out = json.loads(infra.get_container_status("user-service"))
    assert (out["health"], out["restart_count"], out["image"]) == ("unknown", 0, "unknown")


def test_container_status_missing(containers) -> None:
    assert "not found" in json.loads(infra.get_container_status("ghost"))["error"]


def test_flush_cache_runs_flushall(containers) -> None:
    redis = containers["sentinel-redis"] = FakeContainer()
    out = json.loads(infra.flush_cache())
    assert redis.calls == [("exec", "redis-cli FLUSHALL")]
    assert out["output"] == "OK"


def test_flush_cache_without_redis(containers) -> None:
    assert json.loads(infra.flush_cache())["status"] == "failed"


def test_client_is_created_once(monkeypatch) -> None:
    created: list = []
    monkeypatch.setattr(infra, "_docker_client", None)
    monkeypatch.setattr(infra.docker, "from_env", lambda: created.append(1) or object())
    assert infra._get_client() is infra._get_client()
    assert created == [1]
