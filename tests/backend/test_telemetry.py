"""Google Cloud telemetry reader, against in-process fakes of the Prometheus and Cloud Logging APIs."""

from types import SimpleNamespace

import httpx
import pytest

from backend import telemetry as tm

pytestmark = pytest.mark.anyio


def vector(value):
    return {"status": "success", "data": {"resultType": "vector", "result": [{"value": [1700000000, str(value)]}]}}


EMPTY = {"status": "success", "data": {"resultType": "vector", "result": []}}

# A fragment unique to each health query.
UP, CPU, MEM, P95, ERR = (
    "k8s_deployment_available",
    "container_cpu_core_usage_time",
    "container_memory_used_bytes",
    "histogram_quantile",
    "STATUS_CODE_ERROR",
)


@pytest.fixture(autouse=True)
def project(monkeypatch):
    monkeypatch.setattr(tm, "PROJECT", "test-project")
    monkeypatch.setattr(tm, "_snapshot", None)


def labelled(label: str, **values) -> dict:
    """A vector with one series per service, labelled as the grouped queries label them."""

    def key(svc: str) -> str:
        name = svc.replace("_", "-")
        return f"opentelemetry-demo/{name}" if label == "job" else name

    result = [{"metric": {label: key(svc)}, "value": [1700000000, str(v)]} for svc, v in values.items()]
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


@pytest.fixture
def api(monkeypatch):
    """Answer PromQL by substring (`answers[fragment] = body`, first match wins); record every request."""
    answers: dict[str, dict] = {}
    seen: list[httpx.Request] = []
    logs: dict = {"entries": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "logging.googleapis.com":
            return httpx.Response(200, json=logs)
        query = request.url.params.get("query", "")
        for fragment, body in answers.items():
            if fragment in query:
                return httpx.Response(200, json=body)
        return httpx.Response(200, json=EMPTY)

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(tm, "_async_client", client)
    return SimpleNamespace(answers=answers, seen=seen, logs=logs)


def queries_seen(api) -> list[str]:
    return [r.url.params.get("query", "") for r in api.seen]


async def test_prom_query_hits_managed_prometheus(api) -> None:
    api.answers["up"] = vector(1)
    assert await tm.prom_query("up") == 1.0
    assert str(api.seen[0].url).startswith(
        "https://monitoring.googleapis.com/v1/projects/test-project/location/global/prometheus/api/v1/query?"
    )


async def test_prom_query_parses_scalar(api) -> None:
    api.answers["scalar"] = {"status": "success", "data": {"resultType": "scalar", "result": [1700000000, "4.5"]}}
    assert await tm.prom_query("scalar(1)") == 4.5


@pytest.mark.parametrize(
    "body",
    [{"status": "error"}, EMPTY, vector("NaN"), vector("+Inf"), vector("not-a-number")],
    ids=["status-error", "empty", "nan", "inf", "garbage"],
)
async def test_prom_query_returns_none_for_unusable_results(api, body) -> None:
    api.answers["q"] = body
    assert await tm.prom_query("q") is None


async def test_prom_query_raises_on_http_error(monkeypatch) -> None:
    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403)))

    monkeypatch.setattr(tm, "_async_client", client)
    with pytest.raises(httpx.HTTPStatusError):
        await tm.prom_query("up")


async def test_missing_project_is_a_clear_error(api, monkeypatch) -> None:
    monkeypatch.setattr(tm, "PROJECT", "")
    with pytest.raises(RuntimeError, match="SENTINEL_GCP_PROJECT"):
        await tm.prom_query("up")


def test_queries_use_the_slo_span_metrics_and_gke_container_metrics() -> None:
    q = tm.queries("checkout")
    assert 'job=~"(opentelemetry-demo/)?checkout"' in q["error_rate"]
    assert 'span_kind="SPAN_KIND_SERVER"' in q["error_rate"]
    assert q["response_time_ms"].startswith("histogram_quantile(0.95")
    assert 'container_name="checkout"' in q["cpu_percent"]
    # GKE reports a 0 limit when none is set; CPU counts against a real limit only, memory falls back to requests
    assert "container_cpu_limit_cores" in q["cpu_percent"] and ") > 0)" in q["cpu_percent"]
    assert "container_cpu_request_cores" not in q["cpu_percent"]
    assert ") > 0 or sum(kubernetes_io:container_memory_request_bytes" in q["memory_percent"]
    assert 'memory_type="non-evictable"' in q["memory_percent"]
    assert 'k8s_deployment_name="checkout"' in q["up"]


@pytest.mark.parametrize("name", ['cart"} or up{x="', "Cart", "-cart", "a" * 64, ""])
def test_queries_refuse_names_that_are_not_kubernetes_names(name) -> None:
    with pytest.raises(ValueError, match="invalid service name"):
        tm.queries(name)


async def test_health_is_critical_when_no_replica_is_available(api) -> None:
    api.answers[UP] = vector(0)
    health = await tm.get_service_health("payment")
    assert (health["status"], health["up"]) == ("critical", 0)


async def test_health_is_unknown_without_data(api) -> None:
    health = await tm.get_service_health("payment")
    assert (health["status"], health["up"]) == ("unknown", None)


@pytest.mark.parametrize(
    ("cpu", "mem", "expected"),
    [(10, 20, "healthy"), (95, 20, "warning"), (95, 90, "critical")],
)
async def test_health_status_counts_threshold_breaches(api, cpu, mem, expected) -> None:
    api.answers.update({UP: vector(1), CPU: vector(cpu), MEM: vector(mem)})
    health = await tm.get_service_health("frontend")
    assert health["status"] == expected
    assert (health["cpu_percent"], health["memory_percent"], health["up"]) == (float(cpu), float(mem), 1)


async def test_all_services_health_covers_every_service_in_order(api) -> None:
    results = await tm.get_all_services_health()
    assert [r["service"] for r in results] == tm.SERVICES


async def test_check_anomalies_reports_down_service(api) -> None:
    api.answers[UP] = labelled("k8s_deployment_name", payment=0, cart=1)
    out = await tm.check_anomalies("payment")
    assert out["worst_severity"] == "critical"
    assert out["anomalies"][0]["metric"] == "up"
    assert await tm.check_anomalies("cart") is None


async def test_check_anomalies_none_when_healthy(api) -> None:
    api.answers.update({UP: labelled("k8s_deployment_name", cart=1), CPU: labelled("container_name", cart=10)})
    assert await tm.check_anomalies("cart") is None


async def test_check_anomalies_grades_each_metric(api) -> None:
    api.answers.update(
        {
            UP: labelled("k8s_deployment_name", recommendation=1),
            CPU: labelled("container_name", recommendation=85),
            MEM: labelled("container_name", recommendation=110),
        }
    )
    out = await tm.check_anomalies("recommendation")
    assert {a["metric"]: a["severity"] for a in out["anomalies"]} == {
        "cpu_percent": "warning",
        "memory_percent": "critical",
    }
    assert out["worst_severity"] == "critical"


async def test_check_anomalies_error_rate_and_latency(api) -> None:
    api.answers.update(
        {
            UP: labelled("k8s_deployment_name", frontend=1),
            ERR: labelled("job", frontend=0.11),
            P95: labelled("job", frontend=510),
        }
    )
    out = await tm.check_anomalies("frontend")
    assert {a["metric"]: a["severity"] for a in out["anomalies"]} == {
        "error_rate": "warning",
        "response_time_ms": "critical",
    }


async def test_check_anomalies_outside_the_watched_list_queries_that_service(api) -> None:
    api.answers[UP] = vector(0)
    out = await tm.check_anomalies("load-generator")
    assert out["anomalies"][0]["metric"] == "up"
    assert all('k8s_deployment_name="load-generator"' in q for q in queries_seen(api) if UP in q)


async def test_all_services_health_is_six_grouped_queries_and_cached(api, monkeypatch) -> None:
    api.answers.update(
        {
            UP: labelled("k8s_deployment_name", frontend=1, quote=1),
            P95: {
                "status": "success",
                "data": {"result": [{"metric": {"job": "quote"}, "value": [1, "42"]}]},  # quote has no namespace
            },
        }
    )
    first = await tm.get_all_services_health()
    assert len(api.seen) == len(tm.batch_queries()) == 6
    assert all("sum by" in q for q in queries_seen(api))
    by_name = {h["service"]: h for h in first}
    assert by_name["quote"]["response_time_ms"] == 42.0
    assert by_name["frontend"]["status"] == "healthy"
    assert by_name["email"]["status"] == "unknown"  # no data at all

    assert await tm.get_all_services_health() is first  # within CACHE_SECONDS
    assert len(api.seen) == len(tm.batch_queries()) == 6
    monkeypatch.setattr(tm, "CACHE_SECONDS", 0)
    await tm.get_all_services_health()
    assert len(api.seen) == 12


def test_grouped_cpu_and_memory_are_per_container_in_the_demo_namespace() -> None:
    q = tm.batch_queries()
    for metric in ("cpu_percent", "memory_percent"):
        query, label = q[metric]
        assert label == "container_name"
        assert 'namespace_name="otel-demo"' in query


async def test_prom_vector_skips_unusable_series(api) -> None:
    api.answers["x"] = {
        "status": "success",
        "data": {
            "result": [
                {"metric": {"job": "opentelemetry-demo/cart"}, "value": [1, "0.5"]},
                {"metric": {"job": "opentelemetry-demo/ad"}, "value": [1, "NaN"]},
                {"metric": {}, "value": [1, "3"]},
            ]
        },
    }
    assert await tm.prom_vector("x", "job") == {"cart": 0.5}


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
async def test_metric_history_trend(api, values, trend) -> None:
    api.answers[MEM] = matrix(values)
    out = await tm.get_metric_history("recommendation", "memory_percent", 30)
    assert (out["trend"], out["data_points"]) == (trend, len(values))
    assert (out["min"], out["max"], out["statistics"]["latest"]) == (min(values), max(values), values[-1])
    assert "query_range" in str(api.seen[0].url)


async def test_metric_history_skips_bad_points(api) -> None:
    api.answers[CPU] = {"status": "success", "data": {"result": [{"values": [[1, "5"], [2, "NaN"], [3, "7"]]}]}}
    out = await tm.get_metric_history("frontend", "cpu_percent")
    assert out["values"] == [(1.0, 5.0), (3.0, 7.0)]


@pytest.mark.parametrize("metric", ["disk_iops", "up"])
async def test_metric_history_unknown_metric_makes_no_query(api, metric) -> None:
    out = await tm.get_metric_history("frontend", metric)
    assert out["trend"] == "unknown"
    assert api.seen == []


def test_log_filter_scopes_to_the_service_container() -> None:
    f = tm.log_filter("payment", 'card "declined"', 15, "warn")
    assert 'resource.type="k8s_container"' in f
    assert 'resource.labels.namespace_name="otel-demo"' in f
    assert 'resource.labels.container_name="payment"' in f
    assert "severity>=WARNING" in f
    assert '"card \\"declined\\""' in f  # quoted, so the query cannot add filter terms
    assert 'timestamp>="' in f


def test_log_filter_refuses_unknown_severity() -> None:
    with pytest.raises(ValueError, match="unknown severity"):
        tm.log_filter("payment", "", 5, "LOUD")


async def test_search_logs_posts_filter_and_parses_entries(api) -> None:
    api.logs["entries"] = [
        {"timestamp": "2026-12-21T10:00:02Z", "severity": "ERROR", "textPayload": "charge failed\n"},
        {"timestamp": "2026-12-21T10:00:01Z", "jsonPayload": {"message": "slow", "level": "warn"}},
        {"timestamp": "2026-12-21T10:00:00Z", "jsonPayload": {"k": "v"}},
    ]
    logs = await tm.search_logs("charge", "payment", minutes=5, min_severity="ERROR", limit=10)
    assert [(e["message"], e["level"]) for e in logs] == [
        ("charge failed", "ERROR"),
        ("slow", "WARN"),
        ('{"k": "v"}', "INFO"),
    ]
    request = api.seen[0]
    assert str(request.url) == "https://logging.googleapis.com/v2/entries:list"
    body = httpx.Request("POST", "http://x", content=request.content).read()
    assert b'"pageSize":10' in body.replace(b" ", b"")
    assert b"severity>=ERROR" in body


def test_token_falls_back_to_gcloud_without_adc(monkeypatch) -> None:
    def no_adc(scopes):
        raise tm.google.auth.exceptions.DefaultCredentialsError("none")

    def fake_run(argv, **_):
        assert argv == ["gcloud", "auth", "print-access-token"]
        return SimpleNamespace(stdout="tok-123\n")

    monkeypatch.setattr(tm, "_credentials", None)
    monkeypatch.setattr(tm.google.auth, "default", no_adc)
    monkeypatch.setattr(tm.subprocess, "run", fake_run)
    assert tm._token() == "tok-123"
    assert tm._token() == "tok-123"  # cached while valid


def test_batch_cpu_counts_against_positive_limits_only() -> None:
    cpu, _ = tm.batch_queries()["cpu_percent"]
    memory, _ = tm.batch_queries()["memory_percent"]
    assert "container_cpu_limit_cores" in cpu and "> 0)" in cpu
    assert "request_cores" not in cpu
    assert "> 0 or sum by (container_name) (kubernetes_io:container_memory_request_bytes" in memory


def test_latency_threshold_is_per_service() -> None:
    assert tm.thresholds("checkout")["response_time_ms"] == 5000.0
    assert tm.thresholds("product-catalog")["response_time_ms"] == 250.0
    assert tm.thresholds("frontend-proxy")["response_time_ms"] == tm.THRESHOLDS["response_time_ms"]
    assert tm.thresholds(None) == tm.THRESHOLDS
    assert set(tm.LATENCY_MS) <= set(tm.SERVICES)


def test_classify_uses_the_service_latency_threshold() -> None:
    base = {"cpu_percent": 1.0, "memory_percent": 1.0, "error_rate": 0.0, "up": 1}
    assert tm.classify({**base, "service": "checkout", "response_time_ms": 1900.0}) == "healthy"
    assert tm.classify({**base, "service": "product-catalog", "response_time_ms": 320.0}) == "warning"


async def test_prom_query_retries_rate_limits(monkeypatch) -> None:
    replies = iter(
        [httpx.Response(429), httpx.Response(503, headers={"retry-after": "2"}), httpx.Response(200, json=vector(7))]
    )
    waits: list[float] = []

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: next(replies)))

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(tm, "_async_client", client)
    monkeypatch.setattr(tm.asyncio, "sleep", sleep)
    assert await tm.prom_query("up") == 7.0
    assert waits == [1.0, 2.0]


async def test_prom_query_gives_up_after_the_retries(monkeypatch) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429)

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(tm, "_async_client", client)
    monkeypatch.setattr(tm.asyncio, "sleep", sleep)
    with pytest.raises(httpx.HTTPStatusError):
        await tm.prom_query("up")
    assert len(calls) == len(tm.RETRY_DELAYS_S) + 1


async def test_gcloud_login_bills_quota_to_the_project(monkeypatch) -> None:
    creds = tm._GcloudCredentials()
    creds.token = "t"
    creds.expiry = None
    monkeypatch.setattr(tm, "credentials", lambda: creds)
    monkeypatch.setattr(tm, "_token", lambda: "t")
    client = await tm._async_client()
    assert client.headers["x-goog-user-project"] == "test-project"
    await client.aclose()


async def test_an_expired_token_is_refreshed_once(monkeypatch) -> None:
    replies = iter([httpx.Response(401), httpx.Response(200, json=vector(3))])
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return next(replies)

    class Creds:
        token = "old"

        def refresh(self, request) -> None:
            self.token = "new"

    creds = Creds()

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer old"})

    monkeypatch.setattr(tm, "_async_client", client)
    monkeypatch.setattr(tm, "credentials", lambda: creds)
    assert await tm.prom_query("up") == 3.0
    assert seen == ["Bearer old", "Bearer new"]


async def test_a_container_restart_is_a_critical_anomaly(api) -> None:
    """An OOM kill restarts in seconds, between memory samples; the restart count still shows it."""
    api.answers.update(
        {
            UP: labelled("k8s_deployment_name", recommendation=1),
            "container_restart_count": labelled("container_name", recommendation=0.9),
        }
    )
    out = await tm.check_anomalies("recommendation")
    assert out is not None
    assert {a["metric"]: a["severity"] for a in out["anomalies"]} == {"restarts": "critical"}


def test_restarts_are_counted_per_container_over_the_window() -> None:
    query, label = tm.batch_queries()["restarts"]
    assert label == "container_name"
    assert (
        f'increase(kubernetes_io:container_restart_count{{namespace_name="otel-demo"}}[{tm.RESTART_WINDOW}])' in query
    )
    assert "container_restart_count" in tm.queries("cart")["restarts"]


def test_cpu_uses_the_short_window_and_traffic_the_long_one() -> None:
    single = tm.queries("frontend")
    assert f"[{tm.CPU_WINDOW}]" in single["cpu_percent"] and tm.CPU_WINDOW == "2m"
    assert "[5m]" in single["response_time_ms"] and "[5m]" in single["error_rate"]


def test_a_short_window_narrows_latency_errors_and_restarts() -> None:
    """The Verifier reads only the minutes since a fix (live run, P3: 5-minute windows still held the outage)."""
    default, short = tm.queries("checkout"), tm.queries("checkout", 2)
    for metric in ("response_time_ms", "error_rate", "restarts"):
        assert "[5m]" in default[metric] and "[2m]" in short[metric] and "[5m]" not in short[metric]
    assert short["cpu_percent"] == default["cpu_percent"] and short["up"] == default["up"]
    assert "[15m]" in tm.queries("checkout", 99)["error_rate"]
