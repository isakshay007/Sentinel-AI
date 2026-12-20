"""Prometheus and Loki client, against an in-process fake of their HTTP APIs."""

import json
from types import SimpleNamespace

import httpx
import pytest

from backend import prometheus_client as pc

pytestmark = pytest.mark.anyio


def vector(value):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"value": [1700000000, str(value)]}]}}


EMPTY = {"status": "success", "data": {"resultType": "vector", "result": []}}


@pytest.fixture
def prom(monkeypatch):
    """Route PromQL by substring: tests set `answers[fragment] = response-json` (first match wins)."""
    answers: dict[str, dict] = {}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        seen.append(query)
        for fragment, body in answers.items():
            if fragment in query:
                return httpx.Response(200, json=body)
        return httpx.Response(200, json=EMPTY)

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pc, "_async_client", client)
    return SimpleNamespace(answers=answers, seen=seen)


async def test_prom_query_parses_vector(prom) -> None:
    prom.answers["up"] = vector(1)
    assert await pc.prom_query('up{job="x"}') == 1.0


async def test_prom_query_parses_scalar(prom) -> None:
    prom.answers["scalar"] = {"status": "success", "data": {"resultType": "scalar", "result": [1700000000, "4.5"]}}
    assert await pc.prom_query("scalar(1)") == 4.5


async def test_prom_query_takes_latest_of_range_values(prom) -> None:
    body = {"status": "success", "data": {"resultType": "matrix", "result": [{"values": [[1, "1"], [2, "7"]]}]}}
    prom.answers["m"] = body
    assert await pc.prom_query("m") == 7.0


@pytest.mark.parametrize(
    "body",
    [
        {"status": "error"},
        EMPTY,
        vector("NaN"),
        vector("+Inf"),
        vector("not-a-number"),
        {"status": "success", "data": {"resultType": "vector", "result": [{}]}},
        {"status": "success", "data": {"resultType": "scalar", "result": [1, None]}},
    ],
    ids=["status-error", "empty", "nan", "inf", "garbage", "no-value", "scalar-none"],
)
async def test_prom_query_returns_none_for_unusable_results(prom, body) -> None:
    prom.answers["q"] = body
    assert await pc.prom_query("q") is None


async def test_prom_query_raises_on_http_error(monkeypatch) -> None:
    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))

    monkeypatch.setattr(pc, "_async_client", client)
    with pytest.raises(httpx.HTTPStatusError):
        await pc.prom_query("up")


async def test_health_is_critical_when_scrape_target_is_down(prom) -> None:
    prom.answers["up{"] = vector(0)
    health = await pc.get_service_health("user-service")
    assert health["status"] == "critical"
    assert health["up"] == 0


@pytest.mark.parametrize(
    ("cpu", "mem", "expected"),
    [(10, 20, "healthy"), (95, 20, "warning"), (95, 90, "critical")],
)
async def test_health_status_counts_threshold_breaches(prom, cpu, mem, expected) -> None:
    prom.answers.update({"up{": vector(1), "service_cpu": vector(cpu), "service_memory": vector(mem)})
    health = await pc.get_service_health("user-service")
    assert health["status"] == expected
    assert (health["cpu_percent"], health["memory_percent"]) == (float(cpu), float(mem))


async def test_health_falls_back_to_mean_latency_when_histogram_missing(prom) -> None:
    prom.answers.update({"up{": vector(1), "duration_seconds_sum": vector(620)})
    health = await pc.get_service_health("api-gateway")
    assert health["response_time_ms"] == 620.0
    assert health["status"] == "warning"


async def test_all_services_health_covers_every_service(prom) -> None:
    results = await pc.get_all_services_health()
    assert [r["service"] for r in results] == pc.SERVICES


async def test_check_anomalies_reports_down_service(prom) -> None:
    prom.answers["up{"] = vector(0)
    out = await pc.check_anomalies("payment-service")
    assert out["worst_severity"] == "critical"
    assert out["anomalies"][0]["metric"] == "up"


async def test_check_anomalies_none_when_healthy(prom) -> None:
    prom.answers.update({"up{": vector(1), "service_cpu": vector(10)})
    assert await pc.check_anomalies("user-service") is None


async def test_check_anomalies_grades_each_metric(prom) -> None:
    prom.answers.update({"up{": vector(1), "service_cpu": vector(85), "service_memory": vector(110)})
    out = await pc.check_anomalies("user-service")
    by_metric = {a["metric"]: a["severity"] for a in out["anomalies"]}
    assert by_metric == {"cpu_percent": "warning", "memory_percent": "critical"}
    assert out["worst_severity"] == "critical"


async def test_check_anomalies_any_latency_breach_is_critical(prom) -> None:
    prom.answers.update({"up{": vector(1), "histogram_quantile": vector(510)})
    out = await pc.check_anomalies("user-service")
    assert out["anomalies"] == [
        {"metric": "response_time_ms", "value": 510.0, "threshold": 500.0, "severity": "critical"}
    ]


async def test_check_anomalies_only_warnings(prom) -> None:
    prom.answers.update({"up{": vector(1), "service_cpu": vector(81)})
    assert (await pc.check_anomalies("user-service"))["worst_severity"] == "warning"


def matrix(values):
    return {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"values": [[i, str(v)] for i, v in enumerate(values)]}]},
    }


@pytest.mark.parametrize(
    ("values", "trend"),
    [
        ([10, 10, 10, 10, 20, 20, 20, 20], "increasing"),
        ([20, 20, 20, 20, 10, 10, 10, 10], "decreasing"),
        ([10, 10, 10, 10, 10, 10, 10, 10], "stable"),
        ([10, 40, 10, 40, 10, 40, 40, 10], "oscillating"),
        ([10, 20], "unknown"),
    ],
)
async def test_metric_history_trend(prom, values, trend) -> None:
    prom.answers["service_cpu"] = matrix(values)
    out = await pc.get_metric_history("user-service", "cpu_percent", 30)
    assert out["trend"] == trend
    assert out["data_points"] == len(values)
    assert (out["min"], out["max"]) == (min(values), max(values))
    assert out["statistics"]["latest"] == values[-1]


async def test_metric_history_skips_bad_points(prom) -> None:
    prom.answers["service_memory"] = {
        "status": "success",
        "data": {"result": [{"values": [[1, "5"], [2, "bad"], [3, "7"]]}]},
    }
    out = await pc.get_metric_history("user-service", "memory_percent")
    assert out["values"] == [(1.0, 5.0), (3.0, 7.0)]


@pytest.mark.parametrize("answer", [EMPTY, {"status": "error"}])
async def test_metric_history_empty_series(prom, answer) -> None:
    prom.answers["service_cpu"] = answer
    out = await pc.get_metric_history("user-service", "cpu_percent")
    assert (out["data_points"], out["trend"]) == (0, "unknown")


async def test_metric_history_unknown_metric_makes_no_query(prom) -> None:
    out = await pc.get_metric_history("user-service", "disk_iops")
    assert out["trend"] == "unknown"
    assert prom.seen == []


async def test_query_loki_parses_json_and_plain_lines(monkeypatch) -> None:
    captured: list[httpx.Request] = []

    def handler(request):
        captured.append(request)
        line_json = json.dumps({"message": "db timeout", "level": "ERROR"})
        values = [["1700000000000000000", line_json], ["1700000001000000000", "plain text"], ["bad-ts", "x"]]
        return httpx.Response(200, json={"data": {"result": [{"values": values}]}})

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pc, "_async_client", client)
    logs = await pc.query_loki("timeout", "user-service", 5)
    assert [(entry["message"], entry["level"]) for entry in logs] == [
        ("db timeout", "ERROR"),
        ("plain text", "INFO"),
        ("x", "INFO"),
    ]
    assert logs[0]["timestamp"].startswith("2023-11-14T22:13:20")
    assert captured[0].url.params["query"] == '{container=~"sentinel-user-service.*"} |= "timeout"'


def test_deployment_info_reads_container(monkeypatch) -> None:
    container = SimpleNamespace(
        image=SimpleNamespace(tags=["sentinel/user:1"]),
        attrs={"State": {"StartedAt": "2026-12-20T10:00:00Z"}, "RestartCount": 3},
        status="running",
    )
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda name: container))
    monkeypatch.setattr(pc, "_docker_client", client)
    info = pc.get_deployment_info("user-service")
    assert (info["current_image"], info["restart_count"], info["recent_deploy"]) == ("sentinel/user:1", 3, False)


def test_docker_client_created_lazily_once(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(pc, "_docker_client", None)
    monkeypatch.setattr(pc.docker, "from_env", lambda: calls.append(1) or object())
    assert pc._get_docker_client() is pc._get_docker_client()
    assert calls == [1]


async def _seven() -> int:
    return 7


def test_run_sync_without_loop() -> None:
    assert pc._run_sync(_seven()) == 7


async def test_run_sync_inside_running_loop() -> None:
    assert pc._run_sync(_seven()) == 7
