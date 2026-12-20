import json

import pytest

from mcp_servers import metrics_server as ms


def _health(**overrides):
    base = {
        "status": "healthy",
        "cpu_percent": 20.0,
        "memory_percent": 40.0,
        "response_time_ms": 120,
        "error_rate": 0.5,
    }
    return {**base, **overrides}


@pytest.fixture
def health(monkeypatch):
    """Replace Prometheus with a canned health snapshot; returns a setter."""
    state: dict = {"value": _health(), "error": None}

    async def fake_get_service_health(service):
        if state["error"]:
            raise state["error"]
        return state["value"]

    monkeypatch.setattr(ms, "get_service_health", fake_get_service_health)
    return state


def test_get_current_metrics_returns_snapshot(health) -> None:
    out = json.loads(ms.get_current_metrics("user-service"))
    assert out["health_status"] == "healthy"
    assert out["metrics"] == {"cpu_percent": 20.0, "memory_percent": 40.0, "response_time_ms": 120, "error_rate": 0.5}


def test_get_current_metrics_reports_backend_error(health) -> None:
    health["error"] = ConnectionError("prometheus down")
    out = json.loads(ms.get_current_metrics("user-service"))
    assert out["error"] == "prometheus down"
    assert "metrics" not in out


@pytest.mark.parametrize(
    ("value", "anomalous", "severity"),
    [
        (50.0, False, "normal"),  # below threshold
        ("threshold", True, "warning"),  # exactly at threshold
        ("critical", True, "critical"),  # >= 1.2x threshold
    ],
)
def test_detect_anomaly_threshold_bands(health, value, anomalous, severity) -> None:
    threshold = ms.THRESHOLDS["cpu_percent"]
    if value == "threshold":
        value = threshold
    elif value == "critical":
        value = threshold * 1.2
    health["value"] = _health(cpu_percent=value)
    out = json.loads(ms.detect_anomaly("user-service", "cpu_percent"))
    assert out["is_anomalous"] is anomalous
    assert out["severity"] == severity
    assert out["evidence"] == {"current_value": float(value), "threshold": threshold}


@pytest.mark.parametrize("snapshot", [{}, {"status": "unknown"}])
def test_detect_anomaly_treats_unknown_health_as_critical(health, snapshot) -> None:
    health["value"] = snapshot
    out = json.loads(ms.detect_anomaly("user-service", "cpu_percent"))
    assert out["is_anomalous"] is True
    assert out["severity"] == "critical"


def test_detect_anomaly_treats_unreachable_service_as_critical(health) -> None:
    health["error"] = TimeoutError("timed out")
    out = json.loads(ms.detect_anomaly("user-service", "memory_percent"))
    assert out["is_anomalous"] is True
    assert out["severity"] == "critical"
    assert "timed out" in out["message"]


def test_detect_anomaly_unknown_metric_is_never_anomalous(health) -> None:
    out = json.loads(ms.detect_anomaly("user-service", "not_a_metric"))
    assert out["is_anomalous"] is False
    assert out["evidence"]["threshold"] is None


def test_get_metric_history_tags_result(monkeypatch) -> None:
    async def fake_history(service, metric, minutes):
        return {"data_points": [1, 2, 3], "minutes": minutes}

    monkeypatch.setattr(ms, "prom_get_metric_history", fake_history)
    out = json.loads(ms.get_metric_history("payment-service", "error_rate", 15))
    assert out == {
        "data_points": [1, 2, 3],
        "minutes": 15,
        "tool": "get_metric_history",
        "service": "payment-service",
        "metric": "error_rate",
    }


def test_get_metric_history_reports_error(monkeypatch) -> None:
    async def boom(*_):
        raise RuntimeError("no data")

    monkeypatch.setattr(ms, "prom_get_metric_history", boom)
    out = json.loads(ms.get_metric_history("payment-service", "error_rate"))
    assert out["error"] == "no data"


def test_get_recent_errors_counts_logs(monkeypatch) -> None:
    async def fake_loki(query, service, minutes):
        assert (query, service, minutes) == ("error", "api-gateway", 5)
        return [{"level": "ERROR", "message": "a"}, {"level": "ERROR", "message": "b"}]

    monkeypatch.setattr(ms, "query_loki", fake_loki)
    out = json.loads(ms.get_recent_errors("api-gateway", 5))
    assert out["error_count"] == 2


def test_get_recent_errors_reports_error(monkeypatch) -> None:
    async def boom(*_):
        raise RuntimeError("loki down")

    monkeypatch.setattr(ms, "query_loki", boom)
    assert json.loads(ms.get_recent_errors("api-gateway"))["error"] == "loki down"


@pytest.mark.anyio
async def test_tools_work_inside_a_running_event_loop(health) -> None:
    """FastMCP calls sync tools from its own loop; _run must hand the coroutine to a thread."""
    out = json.loads(ms.get_current_metrics("user-service"))
    assert out["health_status"] == "healthy"
