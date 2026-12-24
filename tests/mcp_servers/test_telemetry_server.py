"""Telemetry MCP server: metrics, logs and the service graph, with Google Cloud replaced."""

import json
from typing import Any

import pytest

from backend import telemetry
from mcp_servers import telemetry_server as ts

pytestmark = pytest.mark.anyio

LOGS = [
    {"level": "ERROR", "message": "charge failed"},
    {"level": "WARNING", "message": "slow query"},
    {"level": "WARNING", "message": "retrying"},
]


def _health(**overrides: Any) -> dict[str, Any]:
    base = {
        "status": "healthy",
        "up": 1,
        "cpu_percent": 20.0,
        "memory_percent": 40.0,
        "response_time_ms": 120,
        "error_rate": 0.5,
        "restarts": 0.0,
    }
    return {**base, **overrides}


@pytest.fixture
def health(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"value": _health(), "error": None}

    async def fake(service: str) -> dict[str, Any]:
        if state["error"]:
            raise state["error"]
        return state["value"]

    monkeypatch.setattr(telemetry, "get_service_health", fake)
    return state


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def fake(query: str, service: str, minutes: int, min_severity: str | None = None, limit: int = 100):
        calls.append((query, service, minutes, min_severity, limit))
        return list(LOGS)

    monkeypatch.setattr(telemetry, "search_logs", fake)
    return calls


async def call(tool: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    return json.loads(await tool(*args, **kwargs))


async def test_get_current_metrics_returns_snapshot(health: dict[str, Any]) -> None:
    out = await call(ts.get_current_metrics, "checkout")
    assert out["health_status"] == "healthy" and out["up"] == 1
    assert out["metrics"] == {
        "cpu_percent": 20.0,
        "memory_percent": 40.0,
        "response_time_ms": 120,
        "error_rate": 0.5,
        "restarts": 0.0,
    }
    assert out["thresholds"]["response_time_ms"] == telemetry.thresholds("checkout")["response_time_ms"]


async def test_get_current_metrics_reports_backend_error(health: dict[str, Any]) -> None:
    health["error"] = ConnectionError("monitoring down")
    out = await call(ts.get_current_metrics, "checkout")
    assert out["error"] == "monitoring down" and "metrics" not in out


async def test_detect_anomaly_reports_what_the_champion_detector_sees(health, champion) -> None:
    champion["rows"] = [{"service": "cart", "up": 1.0, "response_time_ms": 900.0, "memory_percent": 20.0}]
    health["value"] = _health(response_time_ms=900.0)
    out = await call(ts.detect_anomaly, "cart", "response_time_ms")
    assert out["is_anomalous"] is True and out["severity"] == "warning"
    assert out["evidence"]["current_value"] == 900.0 and out["evidence"]["threshold"] == pytest.approx(130.0)
    assert out["evidence"]["detector"] == "tiny" and out["evidence"]["score"] > out["evidence"]["detector_threshold"]
    calm = await call(ts.detect_anomaly, "cart", "memory_percent")  # the service is anomalous, this metric is not
    assert calm["is_anomalous"] is False and calm["severity"] == "normal"


async def test_detect_anomaly_on_a_calm_service(health, champion) -> None:
    champion["rows"] = [{"service": "cart", "up": 1.0, "response_time_ms": 100.0}]
    out = await call(ts.detect_anomaly, "cart", "response_time_ms")
    assert out["is_anomalous"] is False and out["evidence"]["score"] < out["evidence"]["detector_threshold"]


async def test_detect_anomaly_treats_no_telemetry_and_errors_as_critical(health, champion) -> None:
    health["value"] = {"status": "unknown"}
    assert (await call(ts.detect_anomaly, "checkout", "cpu_percent"))["severity"] == "critical"
    health["value"] = _health()
    no_minutes = await call(ts.detect_anomaly, "checkout", "cpu_percent")
    assert no_minutes["is_anomalous"] is True and "No recent minutes" in no_minutes["message"]
    health["error"] = TimeoutError("timed out")
    out = await call(ts.detect_anomaly, "checkout", "memory_percent")
    assert out["is_anomalous"] is True and "timed out" in out["message"]


async def test_detect_anomaly_unknown_metric_is_never_anomalous(health, champion) -> None:
    champion["rows"] = [{"service": "checkout", "up": 1.0, "response_time_ms": 900.0}]
    out = await call(ts.detect_anomaly, "checkout", "not_a_metric")
    assert out["is_anomalous"] is False and out["evidence"]["threshold"] is None


async def test_get_metric_history(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(service: str, metric: str, minutes: int) -> dict[str, Any]:
        return {"data_points": [1, 2, 3], "minutes": minutes}

    monkeypatch.setattr(telemetry, "get_metric_history", fake)
    out = await call(ts.get_metric_history, "payment", "error_rate", 15)
    assert out == {
        "tool": "get_metric_history",
        "service": "payment",
        "metric": "error_rate",
        "data_points": [1, 2, 3],
        "minutes": 15,
    }

    async def boom(*_: Any) -> None:
        raise RuntimeError("no data")

    monkeypatch.setattr(telemetry, "get_metric_history", boom)
    assert (await call(ts.get_metric_history, "payment", "error_rate"))["error"] == "no data"


async def test_search_logs_passes_filters_and_caps(logs: list[tuple[Any, ...]]) -> None:
    out = await call(ts.search_logs, "timeout", "payment", severity="WARNING", minutes_ago=15, max_results=2)
    assert logs == [("timeout", "payment", 15, "WARNING", 2)]
    assert out["total_matches"] == 2


async def test_recent_errors_includes_warnings_by_default(logs: list[tuple[Any, ...]]) -> None:
    out = await call(ts.get_recent_errors, "payment")
    assert logs[0][3] == "WARNING"
    assert out["summary"] == {"total_entries": 3, "by_level": {"ERROR": 1, "WARNING": 2}}
    await ts.get_recent_errors("payment", include_warnings=False)
    assert logs[1][3] == "ERROR"


async def test_log_tools_report_backend_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("logging down")

    monkeypatch.setattr(telemetry, "search_logs", boom)
    assert (await call(ts.search_logs, "x", "payment"))["error"] == "logging down"
    assert (await call(ts.get_recent_errors, "payment"))["error"] == "logging down"


async def test_service_graph_from_traces(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"metric": {"client": "frontend", "server": "cart"}},
        {"metric": {"client": "frontend", "server": "ad"}},
        {"metric": {"client": "cart", "server": "redis"}},  # the cache, as its client spans name it
        {"metric": {"client": "cart", "server": "cart"}},  # self-calls are not edges
        {"metric": {"client": "cart", "server": "unknown"}},  # not a demo service
        {"metric": {"client": "frontend", "server": "currency"}},
        {"metric": {"client": "load-generator", "server": "frontend-proxy"}},
    ]

    class Resp:
        def json(self) -> dict[str, Any]:
            return {"status": "success", "data": {"result": rows}}

    class Client:
        async def __aenter__(self) -> "Client":
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

    async def client() -> Client:
        return Client()

    async def send(_c: Any, method: str, url: str, **kw: Any) -> Resp:
        assert "traces_service_graph_request_total" in kw["params"]["query"]
        return Resp()

    monkeypatch.setattr(telemetry, "_async_client", client)
    monkeypatch.setattr(telemetry, "_send", send)
    monkeypatch.setattr(telemetry, "_prom_base", lambda: "https://prom")
    out = await call(ts.get_service_graph)
    assert out["source"] == "traces"
    graph = out["graph"]
    assert graph["cart"] == ["valkey-cart"]
    assert "load-generator" not in graph
    assert {"ad", "cart", "currency"} <= set(graph["frontend"])
    assert graph["shipping"] == ["quote"]  # a path quiet in the window still comes from the static map


async def test_service_graph_falls_back_to_the_known_architecture(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_client() -> None:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set")

    monkeypatch.setattr(telemetry, "_async_client", no_client)
    out = await call(ts.get_service_graph)
    assert out["source"] == "static" and out["graph"]["cart"] == ["valkey-cart"]
