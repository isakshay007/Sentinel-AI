"""Read the target system's telemetry from Google Cloud (ADR-0005).

Metrics: PromQL against Managed Service for Prometheus. Error rate and p95 latency come from the span metrics
behind the SLOs (docs/v2/slo.md); CPU and memory from GKE's free container system metrics, as a percentage of
the container's limit (or request, when it has no limit); "up" from the collector's cluster metrics.
Logs: Cloud Logging, the service's containers in the demo namespace.

Every agent tool and the console read health through this module, with the same keys as v1:
`cpu_percent`, `memory_percent`, `response_time_ms`, `error_rate`, `up`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import os
import re
import subprocess
import time
from statistics import mean
from typing import Any

import google.auth
import google.auth.credentials
import google.auth.exceptions
import google.auth.transport.requests
import httpx

logger = logging.getLogger(__name__)

PROJECT = os.getenv("SENTINEL_GCP_PROJECT", "")
NAMESPACE = os.getenv("SENTINEL_TARGET_NAMESPACE", "otel-demo")
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]

# The demo services Sentinel watches. All but valkey-cart answer requests, so they have span metrics.
SERVICES = [
    "frontend-proxy",
    "frontend",
    "cart",
    "checkout",
    "payment",
    "product-catalog",
    "recommendation",
    "currency",
    "shipping",
    "quote",
    "ad",
    "email",
    "valkey-cart",
]

THRESHOLDS = {
    "memory_percent": 85.0,
    "cpu_percent": 80.0,
    "error_rate": 0.10,
    "response_time_ms": 500.0,  # the S2 latency threshold
    # Container restarts in the last RESTART_WINDOW. An OOM kill restarts in seconds, between the 60 s memory
    # samples, so memory_percent alone misses it (recommendation-memory on GKE, 2026-12-21). 0.5, not 1:
    # increase() extrapolates, so one restart can read as 0.9.
    "restarts": 0.5,
}
# Long enough for a few 60 s samples, short enough that a restart the Strategist already fixed stops alarming
# soon after: with 10m it kept reopening recommendation's incident, which hid frontend's CPU fault as a cascade.
RESTART_WINDOW = "5m"
# CPU usage is sampled every 60 s: a 2-minute rate has two or three samples and reached 80 % two minutes after
# the frontend-cpu fault on GKE (2026-12-21), where a 5-minute rate took four and a half.
CPU_WINDOW = "2m"

# p95 latency per service where 500 ms does not fit, on the span histogram's bucket edges (docs/v2/slo.md).
# From the demo's own p95 under the load generator on GKE (2026-12-21): checkout's PlaceOrder fans out to six
# services and runs up to ~1.8 s; ad sits at ~450 ms; the other backends stay under 40 ms, where 250 ms
# still catches a 300 ms network delay (the catalog-latency fault).
LATENCY_MS = {
    "checkout": 5000.0,
    "ad": 1000.0,
    "cart": 250.0,
    "currency": 250.0,
    "payment": 250.0,
    "product-catalog": 250.0,
    "quote": 250.0,
    "shipping": 250.0,
}


# What each demo service calls (OpenTelemetry Demo architecture): the dependency graph when the traces' service
# graph has no data yet (servicegraph connector, deploy/otel-demo/values-gke.yaml).
DEPENDENCIES: dict[str, list[str]] = {
    "frontend-proxy": ["frontend"],
    "frontend": ["ad", "cart", "checkout", "currency", "product-catalog", "recommendation", "shipping"],
    "checkout": ["cart", "currency", "email", "payment", "product-catalog", "shipping"],
    "cart": ["valkey-cart"],
    "recommendation": ["product-catalog"],
    "shipping": ["quote"],
}


def thresholds(service: str | None) -> dict[str, float]:
    """THRESHOLDS with the service's own latency threshold."""
    out = dict(THRESHOLDS)
    if service in LATENCY_MS:
        out["response_time_ms"] = LATENCY_MS[service]
    return out


# --- credentials -------------------------------------------------------------------------------------


class _GcloudCredentials(google.auth.credentials.Credentials):
    """The gcloud CLI's login, for local runs without Application Default Credentials."""

    def refresh(self, request: Any) -> None:
        out = subprocess.run(
            ["gcloud", "auth", "print-access-token"],  # noqa: S607 - gcloud from PATH, local runs only
            capture_output=True,
            text=True,
            check=True,
        )
        self.token = out.stdout.strip()
        # gcloud hands back its cached token, which may be close to expiry; ask again every few minutes
        self.expiry = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=5)


_credentials: google.auth.credentials.Credentials | None = None


def credentials() -> google.auth.credentials.Credentials:
    """Application Default Credentials (Workload Identity on GKE), else the gcloud login; shared with the LLM."""
    global _credentials
    if _credentials is None:
        try:
            _credentials, _ = google.auth.default(scopes=SCOPES)
        except google.auth.exceptions.DefaultCredentialsError:
            _credentials = _GcloudCredentials()
    return _credentials


def _token() -> str:
    """A bearer token from credentials(), refreshed when it has expired."""
    creds = credentials()
    if not creds.valid:
        creds.refresh(google.auth.transport.requests.Request())
    return str(creds.token)


def _project() -> str:
    if not PROJECT:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set: Sentinel reads telemetry from Google Cloud (ADR-0005)")
    return PROJECT


async def _async_client() -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {_token()}"}
    if isinstance(credentials(), _GcloudCredentials):
        # A user login's API quota is otherwise charged to the gcloud CLI's shared project
        headers["x-goog-user-project"] = _project()
    return httpx.AsyncClient(timeout=15.0, headers=headers)


RETRY_STATUS = (429, 503)
RETRY_DELAYS_S = (1.0, 2.0, 4.0)


async def _send(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """One request, retried on 429 and 503 (Managed Prometheus rate-limits bursts) with backoff or Retry-After,
    and once with a fresh token on 401 (an expired token)."""
    for delay in (*RETRY_DELAYS_S, None):
        resp = await client.request(method, url, **kwargs)
        if resp.status_code == 401 and delay is not None:
            creds = credentials()
            await asyncio.to_thread(creds.refresh, google.auth.transport.requests.Request())
            client.headers["Authorization"] = f"Bearer {creds.token}"
            resp = await client.request(method, url, **kwargs)
        if resp.status_code not in RETRY_STATUS or delay is None:
            break
        retry_after = resp.headers.get("retry-after", "")
        wait = min(float(retry_after), 10.0) if retry_after.isdigit() else delay
        logger.info("telemetry %s %s: HTTP %s, retrying in %.0f s", method, url.split("?")[0], resp.status_code, wait)
        await asyncio.sleep(wait)
    resp.raise_for_status()
    return resp


def _prom_base() -> str:
    return f"https://monitoring.googleapis.com/v1/projects/{_project()}/location/global/prometheus/api/v1"


# --- PromQL ------------------------------------------------------------------------------------------


_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def check_service(service: str) -> str:
    """A Kubernetes name, nothing else: service names reach PromQL and log filters, and may come from the LLM."""
    if not _NAME.fullmatch(service):
        raise ValueError(f"invalid service name {service!r}")
    return service


def _job(service: str) -> str:
    # The demo sets service.namespace on most services (job "opentelemetry-demo/<name>"), not on all (quote).
    return f'job=~"(opentelemetry-demo/)?{service}"'


def _container(service: str) -> str:
    return f'namespace_name="{NAMESPACE}",container_name="{service}"'


def queries(service: str, window_minutes: int | None = None) -> dict[str, str]:
    """PromQL for each health metric of one service. ``window_minutes`` narrows the latency, error-rate and
    restart windows (default 5): the Verifier reads only the minutes since a fix, not the outage before it."""
    check_service(service)
    w = f"{max(1, min(int(window_minutes), 15))}m" if window_minutes else "5m"
    restarts = w if window_minutes else RESTART_WINDOW
    server = f'{_job(service)},span_kind="SPAN_KIND_SERVER"'
    cpu_used = f"sum(rate(kubernetes_io:container_cpu_core_usage_time{{{_container(service)}}}[{CPU_WINDOW}]))"
    # CPU counts against the limit only: requests are small (50m) and bursting past them is normal, so a
    # percent of the request would page on idle services. No limit, no CPU percent.
    cpu_cap = f"(sum(kubernetes_io:container_cpu_limit_cores{{{_container(service)}}}) > 0)"
    mem_used = f'sum(kubernetes_io:container_memory_used_bytes{{{_container(service)},memory_type="non-evictable"}})'
    mem_cap = (
        f"(sum(kubernetes_io:container_memory_limit_bytes{{{_container(service)}}}) > 0"
        f" or sum(kubernetes_io:container_memory_request_bytes{{{_container(service)}}}))"
    )
    return {
        "up": f'sum(k8s_deployment_available{{k8s_namespace_name="{NAMESPACE}",k8s_deployment_name="{service}"}})',
        "cpu_percent": f"100 * {cpu_used} / {cpu_cap}",
        "memory_percent": f"100 * {mem_used} / {mem_cap}",
        "restarts": f"sum(increase(kubernetes_io:container_restart_count{{{_container(service)}}}[{restarts}]))",
        "response_time_ms": (
            "histogram_quantile(0.95, sum by (le) "
            f"(rate(traces_span_metrics_duration_milliseconds_bucket{{{server}}}[{w}])))"
        ),
        "error_rate": (
            f'sum(rate(traces_span_metrics_calls_total{{{server},status_code="STATUS_CODE_ERROR"}}[{w}]))'
            f" / sum(rate(traces_span_metrics_calls_total{{{server}}}[{w}]))"
        ),
    }


def batch_queries() -> dict[str, tuple[str, str]]:
    """PromQL for each health metric of every service at once: metric -> (query, label naming the service).

    Six queries per poll instead of six per service; the console and the Watcher share the result.
    """
    ns = f'namespace_name="{NAMESPACE}"'
    server = 'span_kind="SPAN_KIND_SERVER"'

    by = "sum by (container_name)"

    def ratio(used: str, limit: str, request: str | None = None) -> str:
        # GKE reports a limit of 0 for a container without one, so only a positive limit counts.
        cap = f"({by} ({limit}) > 0)" if request is None else f"({by} ({limit}) > 0 or {by} ({request}))"
        return f"100 * {by} ({used}) / {cap}"

    return {
        "up": (
            f'sum by (k8s_deployment_name) (k8s_deployment_available{{k8s_namespace_name="{NAMESPACE}"}})',
            "k8s_deployment_name",
        ),
        "cpu_percent": (
            ratio(
                f"rate(kubernetes_io:container_cpu_core_usage_time{{{ns}}}[{CPU_WINDOW}])",
                f"kubernetes_io:container_cpu_limit_cores{{{ns}}}",
            ),
            "container_name",
        ),
        "memory_percent": (
            ratio(
                f'kubernetes_io:container_memory_used_bytes{{{ns},memory_type="non-evictable"}}',
                f"kubernetes_io:container_memory_limit_bytes{{{ns}}}",
                f"kubernetes_io:container_memory_request_bytes{{{ns}}}",
            ),
            "container_name",
        ),
        "restarts": (
            f"sum by (container_name) (increase(kubernetes_io:container_restart_count{{{ns}}}[{RESTART_WINDOW}]))",
            "container_name",
        ),
        "response_time_ms": (
            "histogram_quantile(0.95, sum by (le, job) "
            f"(rate(traces_span_metrics_duration_milliseconds_bucket{{{server}}}[5m])))",
            "job",
        ),
        "error_rate": (
            f'sum by (job) (rate(traces_span_metrics_calls_total{{{server},status_code="STATUS_CODE_ERROR"}}[5m]))'
            f" / sum by (job) (rate(traces_span_metrics_calls_total{{{server}}}[5m]))",
            "job",
        ),
    }


def _number(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


async def prom_query(query: str) -> float | None:
    """Instant PromQL query; the first series' value, or None when there is no data."""
    async with await _async_client() as client:
        resp = await _send(client, "GET", f"{_prom_base()}/query", params={"query": query})
        data = resp.json()
    result = data.get("data", {}).get("result", [])
    if data.get("status") != "success" or not result:
        return None
    if data["data"].get("resultType") == "scalar":
        return _number(result[1])
    return _number(result[0]["value"][1])


async def prom_vector(query: str, label: str) -> dict[str, float]:
    """Instant query returning many series: {value of `label`: value}. Span-metric jobs are reduced to the
    service name ("opentelemetry-demo/checkout" -> "checkout")."""
    async with await _async_client() as client:
        resp = await _send(client, "GET", f"{_prom_base()}/query", params={"query": query})
        data = resp.json()
    if data.get("status") != "success":
        return {}
    out: dict[str, float] = {}
    for series in data.get("data", {}).get("result", []):
        key = series.get("metric", {}).get(label)
        value = _number((series.get("value") or [None, None])[1])
        if key and value is not None:
            out[key.rsplit("/", 1)[-1]] = value
    return out


async def prom_range_query(query: str, minutes_back: int = 60, step: str = "60s") -> list[tuple[float, float]]:
    """Range PromQL query; (timestamp, value) of the first series."""
    end = time.time()
    async with await _async_client() as client:
        resp = await _send(
            client,
            "GET",
            f"{_prom_base()}/query_range",
            params={"query": query, "start": end - minutes_back * 60, "end": end, "step": step},
        )
        data = resp.json()
    result = data.get("data", {}).get("result", [])
    if data.get("status") != "success" or not result:
        return []
    out = []
    for ts, v in result[0].get("values", []):
        value = _number(v)
        if value is not None:
            out.append((float(ts), value))
    return out


async def prom_range_vector(
    query: str, label: str, start: float, end: float, step_s: int = 60
) -> dict[str, list[tuple[float, float]]]:
    """Range query returning many series: {value of `label`: [(timestamp, value)]}, named as prom_vector does.
    Used by the BigQuery export (ml/export.py), which keeps every minute the Watcher could have seen."""
    async with await _async_client() as client:
        resp = await _send(
            client,
            "GET",
            f"{_prom_base()}/query_range",
            params={"query": query, "start": start, "end": end, "step": f"{step_s}s"},
        )
        data = resp.json()
    if data.get("status") != "success":
        return {}
    out: dict[str, list[tuple[float, float]]] = {}
    for series in data.get("data", {}).get("result", []):
        key = series.get("metric", {}).get(label)
        if not key:
            continue
        points = [(float(ts), v) for ts, raw in series.get("values", []) if (v := _number(raw)) is not None]
        out.setdefault(key.rsplit("/", 1)[-1], []).extend(points)
    return out


# --- health ------------------------------------------------------------------------------------------


def classify(health: dict[str, Any]) -> str:
    """healthy / warning / critical from the number of thresholds breached; critical when down."""
    if health.get("up") == 0:
        return "critical"
    limits = thresholds(health.get("service"))
    breaches = sum(1 for m, limit in limits.items() if health.get(m, 0.0) >= limit)
    return "healthy" if breaches == 0 else "warning" if breaches == 1 else "critical"


def _health(service: str, values: dict[str, float | None]) -> dict[str, Any]:
    values = dict(values)
    up = values.pop("up", None)
    health: dict[str, Any] = {name: float(v) if v is not None else 0.0 for name, v in values.items()}
    health.update(service=service, up=(1 if up > 0 else 0) if up is not None else None)
    known = up is not None or any(v is not None for v in values.values())
    health["status"] = classify(health) if known else "unknown"
    return health


async def get_service_health(service: str, window_minutes: int | None = None) -> dict[str, Any]:
    """One service's health snapshot; the shape the console and agents use."""
    return _health(service, {name: await prom_query(q) for name, q in queries(service, window_minutes).items()})


CACHE_SECONDS = 10.0
_snapshot: tuple[float, list[dict[str, Any]]] | None = None


async def get_all_services_health() -> list[dict[str, Any]]:
    """Every watched service's health from five grouped queries, reused for CACHE_SECONDS (the console polls
    and the Watcher checks each service; the data itself changes about once a minute)."""
    global _snapshot
    if _snapshot and time.monotonic() - _snapshot[0] < CACHE_SECONDS:
        return _snapshot[1]
    vectors = {name: await prom_vector(q, label) for name, (q, label) in batch_queries().items()}
    result = [_health(s, {name: vec.get(s) for name, vec in vectors.items()}) for s in SERVICES]
    _snapshot = (time.monotonic(), result)
    return result


async def check_anomalies(service: str) -> dict[str, Any] | None:
    """None when healthy; otherwise the breached metrics with a severity each."""
    if service in SERVICES:
        health = next(h for h in await get_all_services_health() if h["service"] == service)
    else:
        health = await get_service_health(service)
    anomalies: list[dict[str, Any]] = []
    if health["up"] == 0:
        anomalies.append({"metric": "up", "value": 0, "threshold": 1, "severity": "critical"})
    for metric, limit in thresholds(service).items():
        value = float(health.get(metric, 0.0))
        if value >= limit:
            # Latency over the S2 threshold is always critical (users feel it first), and so is a restart.
            critical = value >= limit * 1.2 or metric in ("response_time_ms", "restarts")
            anomalies.append(
                {
                    "metric": metric,
                    "value": value,
                    "threshold": limit,
                    "severity": "critical" if critical else "warning",
                }
            )
    if not anomalies:
        return None
    worst = "critical" if any(a["severity"] == "critical" for a in anomalies) else "warning"
    return {"service": service, "anomalies": anomalies, "worst_severity": worst, "detection_metrics": health}


def summarize(series: list[tuple[float, float]]) -> dict[str, Any]:
    """Trend summary of a series: first vs last quarter, with min, max, average and latest."""
    empty = {"data_points": 0, "trend": "unknown", "values": [], "min": 0.0, "max": 0.0, "avg": 0.0}
    if not series:
        return empty
    values = [v for _, v in series]
    n, lo, hi, avg = len(values), min(values), max(values), mean(values)
    trend, change = "unknown", 0.0
    if n >= 4:
        chunk = max(1, n // 4)
        first, last = mean(values[:chunk]), mean(values[-chunk:])
        trend = (
            "increasing"
            if last > first * 1.2
            else "decreasing"
            if last < first * 0.8
            else "oscillating"
            if hi - lo > avg * 0.5
            else "stable"
        )
        change = (last - first) / first * 100.0 if first > 0 else 0.0
    return {
        "data_points": n,
        "trend": trend,
        "values": series,
        "min": lo,
        "max": hi,
        "avg": avg,
        "statistics": {"trend": trend, "change_percent": change, "min": lo, "max": hi, "latest": values[-1]},
    }


async def get_metric_history(service: str, metric: str, minutes: int = 60) -> dict[str, Any]:
    promql = queries(service).get(metric) if metric != "up" else None
    if not promql:
        return summarize([])
    return summarize(await prom_range_query(promql, minutes_back=minutes))


# --- logs --------------------------------------------------------------------------------------------


SEVERITIES = ("DEBUG", "INFO", "NOTICE", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY")


def log_filter(service: str, query: str, minutes: int, min_severity: str | None = None) -> str:
    check_service(service)
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    parts = [
        'resource.type="k8s_container"',
        f'resource.labels.namespace_name="{NAMESPACE}"',
        f'resource.labels.container_name="{service}"',
        f'timestamp>="{since}"',
    ]
    if min_severity:
        level = "WARNING" if min_severity.upper() == "WARN" else min_severity.upper()
        if level not in SEVERITIES:
            raise ValueError(f"unknown severity {min_severity!r}")
        parts.append(f"severity>={level}")
    if query:
        parts.append(json.dumps(query))  # a quoted string searches every field
    return " AND ".join(parts)


def _entry(e: dict[str, Any]) -> dict[str, Any]:
    payload = e.get("jsonPayload") or {}
    message = e.get("textPayload") or payload.get("message") or payload.get("msg") or json.dumps(payload)[:500]
    level = e.get("severity") or payload.get("level") or "INFO"
    return {"timestamp": e.get("timestamp", ""), "message": str(message).strip(), "level": str(level).upper()}


async def search_logs(
    query: str, service: str, minutes: int = 10, min_severity: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """Newest first: {timestamp, message, level} for the service's containers.

    GKE gives stdout INFO and stderr ERROR unless the line is JSON with its own severity.
    """
    body = {
        "resourceNames": [f"projects/{_project()}"],
        "filter": log_filter(service, query, minutes, min_severity),
        "orderBy": "timestamp desc",
        "pageSize": limit,
    }
    async with await _async_client() as client:
        resp = await _send(client, "POST", "https://logging.googleapis.com/v2/entries:list", json=body)
        data = resp.json()
    return [_entry(e) for e in data.get("entries", [])]


# --- dependency graph ----------------------------------------------------------------------------------


SERVICE_GRAPH_QUERY = "sum by (client, server) (rate(traces_service_graph_request_total[15m])) > 0"


# Spans name some peers by protocol, not by workload: the cart's cache is "redis" in its client spans.
GRAPH_ALIASES = {"redis": "valkey-cart", "valkey": "valkey-cart"}


async def service_graph() -> tuple[dict[str, list[str]], str]:
    """Who calls whom: ``({caller: [callees]}, source)``, between the demo's services only. The traces' service
    graph (edges seen in the last 15 minutes) when it has data, joined with the static DEPENDENCIES so a call
    path that was quiet in that window is not lost; else the static DEPENDENCIES alone."""
    edges: dict[str, set[str]] = {}
    known = set(SERVICES)
    try:
        async with await _async_client() as client:
            r = await _send(client, "GET", f"{_prom_base()}/query", params={"query": SERVICE_GRAPH_QUERY})
            for row in r.json().get("data", {}).get("result", []):
                labels = row.get("metric", {})
                caller = GRAPH_ALIASES.get(labels.get("client", ""), labels.get("client"))
                callee = GRAPH_ALIASES.get(labels.get("server", ""), labels.get("server"))
                if caller in known and callee in known and caller != callee:
                    edges.setdefault(caller, set()).add(callee)
    except Exception as exc:
        logger.debug("service graph unavailable: %s", exc)
    if not edges:
        return {k: list(v) for k, v in DEPENDENCIES.items()}, "static"
    for caller, callees in DEPENDENCIES.items():
        edges.setdefault(caller, set()).update(callees)
    return {k: sorted(v) for k, v in edges.items()}, "traces"
