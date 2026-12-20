import json

import pytest

from mcp_servers import logs_server as ls

LOGS = [
    {"level": "ERROR", "message": "db timeout"},
    {"level": "warn", "message": "slow query"},
    {"level": "WARNING", "message": "retrying"},
    {"level": "INFO", "message": "ok"},
    {"message": "no level"},
]


@pytest.fixture
def loki(monkeypatch):
    calls: list = []

    async def fake_query_loki(query, service, minutes):
        calls.append((query, service, minutes))
        return list(LOGS)

    monkeypatch.setattr(ls, "query_loki", fake_query_loki)
    return calls


def test_search_logs_requires_service(loki) -> None:
    out = json.loads(ls.search_logs("timeout"))
    assert "service is required" in out["error"]
    assert loki == []


def test_search_logs_passes_query_and_window(loki) -> None:
    out = json.loads(ls.search_logs("timeout", service="user-service", minutes_ago=15))
    assert loki == [("timeout", "user-service", 15)]
    assert out["total_matches"] == len(LOGS)


def test_search_logs_filters_severity_case_insensitively(loki) -> None:
    out = json.loads(ls.search_logs("x", severity="warn", service="user-service"))
    assert [r["message"] for r in out["results"]] == ["slow query"]


def test_search_logs_caps_results(loki) -> None:
    out = json.loads(ls.search_logs("x", service="user-service", max_results=2))
    assert len(out["results"]) == 2


def test_search_logs_reports_backend_error(monkeypatch) -> None:
    async def boom(*_):
        raise RuntimeError("loki down")

    monkeypatch.setattr(ls, "query_loki", boom)
    assert json.loads(ls.search_logs("x", service="user-service"))["error"] == "loki down"


def test_recent_errors_includes_warnings_by_default(loki) -> None:
    out = json.loads(ls.get_recent_errors(service="user-service"))
    assert [r["message"] for r in out["results"]] == ["db timeout", "slow query", "retrying"]
    assert out["summary"]["total_entries"] == 3


def test_recent_errors_can_exclude_warnings(loki) -> None:
    out = json.loads(ls.get_recent_errors(service="user-service", include_warnings=False))
    assert [r["message"] for r in out["results"]] == ["db timeout"]


def test_recent_errors_requires_service(loki) -> None:
    assert "service is required" in json.loads(ls.get_recent_errors())["error"]


def test_recent_errors_reports_backend_error(monkeypatch) -> None:
    async def boom(*_):
        raise RuntimeError("loki down")

    monkeypatch.setattr(ls, "query_loki", boom)
    assert json.loads(ls.get_recent_errors(service="user-service"))["error"] == "loki down"
