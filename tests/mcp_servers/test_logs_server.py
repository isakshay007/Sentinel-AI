import json

import pytest

from mcp_servers import logs_server as ls

LOGS = [
    {"level": "ERROR", "message": "charge failed"},
    {"level": "WARNING", "message": "slow query"},
    {"level": "WARNING", "message": "retrying"},
]


@pytest.fixture
def logs(monkeypatch):
    """Cloud Logging stand-in: records each call's arguments, returns LOGS."""
    calls: list = []

    async def fake_read_logs(query, service, minutes, min_severity=None, limit=100):
        calls.append((query, service, minutes, min_severity, limit))
        return list(LOGS)

    monkeypatch.setattr(ls, "read_logs", fake_read_logs)
    return calls


def test_search_logs_requires_service(logs) -> None:
    out = json.loads(ls.search_logs("timeout"))
    assert "service is required" in out["error"]
    assert logs == []


def test_search_logs_passes_query_severity_window_and_limit(logs) -> None:
    out = json.loads(ls.search_logs("timeout", severity="warn", service="payment", minutes_ago=15, max_results=5))
    assert logs == [("timeout", "payment", 15, "warn", 5)]
    assert out["total_matches"] == len(LOGS)


def test_search_logs_caps_results(logs) -> None:
    out = json.loads(ls.search_logs("x", service="payment", max_results=2))
    assert len(out["results"]) == 2


def test_search_logs_reports_backend_error(monkeypatch) -> None:
    async def boom(*_, **__):
        raise RuntimeError("logging down")

    monkeypatch.setattr(ls, "read_logs", boom)
    assert json.loads(ls.search_logs("x", service="payment"))["error"] == "logging down"


def test_recent_errors_includes_warnings_by_default(logs) -> None:
    out = json.loads(ls.get_recent_errors(service="payment"))
    assert logs[0][3] == "WARNING"
    assert out["summary"] == {"total_entries": 3, "by_service": {"payment": {"ERROR": 1, "WARNING": 2}}}


def test_recent_errors_can_exclude_warnings(logs) -> None:
    ls.get_recent_errors(service="payment", include_warnings=False)
    assert logs[0][3] == "ERROR"


def test_recent_errors_requires_service(logs) -> None:
    assert "service is required" in json.loads(ls.get_recent_errors())["error"]


def test_recent_errors_reports_backend_error(monkeypatch) -> None:
    async def boom(*_, **__):
        raise RuntimeError("logging down")

    monkeypatch.setattr(ls, "read_logs", boom)
    assert json.loads(ls.get_recent_errors(service="payment"))["error"] == "logging down"
