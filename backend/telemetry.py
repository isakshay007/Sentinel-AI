"""Read the target system's telemetry from Google Cloud (ADR-0005).

Metrics: PromQL against Managed Service for Prometheus. Error rate and p95 latency come from the span metrics
behind the SLOs (docs/v2/slo.md); CPU and memory from GKE's free container system metrics, as a percentage of
the container's limit (or request, when it has no limit); "up" from the collector's cluster metrics.
Logs: Cloud Logging, the service's containers in the demo namespace.

Every agent tool and the console read health through this module, with the same keys as v1:
`cpu_percent`, `memory_percent`, `response_time_ms`, `error_rate`, `up`.
"""

from __future__ import annotations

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
}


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
        self.expiry = dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(minutes=45)


_credentials: google.auth.credentials.Credentials | None = None


def _token() -> str:
    """A bearer token: Application Default Credentials (Workload Identity on GKE), else the gcloud login."""
    global _credentials
    if _credentials is None:
        try:
            _credentials, _ = google.auth.default(scopes=SCOPES)
        except google.auth.exceptions.DefaultCredentialsError:
            _credentials = _GcloudCredentials()
    if not _credentials.valid:
        _credentials.refresh(google.auth.transport.requests.Request())
    return str(_credentials.token)


def _project() -> str:
    if not PROJECT:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set: Sentinel reads telemetry from Google Cloud (ADR-0005)")
    return PROJECT


async def _async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15.0, headers={"Authorization": f"Bearer {_token()}"})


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


def queries(service: str) -> dict[str, str]:
    """PromQL for each health metric of one service."""
    check_service(service)
    server = f'{_job(service)},span_kind="SPAN_KIND_SERVER"'
    cpu_used = f"sum(rate(kubernetes_io:container_cpu_core_usage_time{{{_container(service)}}}[5m]))"
    cpu_cap = (
        f"(sum(kubernetes_io:container_cpu_limit_cores{{{_container(service)}}})"
        f" or sum(kubernetes_io:container_cpu_request_cores{{{_container(service)}}}))"
    )
    mem_used = f'sum(kubernetes_io:container_memory_used_bytes{{{_container(service)},memory_type="non-evictable"}})'
    mem_cap = (
        f"(sum(kubernetes_io:container_memory_limit_bytes{{{_container(service)}}})"
        f" or sum(kubernetes_io:container_memory_request_bytes{{{_container(service)}}}))"
    )
    return {
        "up": f'sum(k8s_deployment_available{{k8s_namespace_name="{NAMESPACE}",k8s_deployment_name="{service}"}})',
        "cpu_percent": f"100 * {cpu_used} / {cpu_cap}",
        "memory_percent": f"100 * {mem_used} / {mem_cap}",
        "response_time_ms": (
            "histogram_quantile(0.95, sum by (le) "
            f"(rate(traces_span_metrics_duration_milliseconds_bucket{{{server}}}[5m])))"
        ),
        "error_rate": (
            f'sum(rate(traces_span_metrics_calls_total{{{server},status_code="STATUS_CODE_ERROR"}}[5m]))'
            f" / sum(rate(traces_span_metrics_calls_total{{{server}}}[5m]))"
        ),
    }


def batch_queries() -> dict[str, tuple[str, str]]:
    """PromQL for each health metric of every service at once: metric -> (query, label naming the service).

    Five queries per poll instead of five per service; the console and the Watcher share the result.
    """
    ns = f'namespace_name="{NAMESPACE}"'
    server = 'span_kind="SPAN_KIND_SERVER"'

    def ratio(used: str, limit: str, request: str) -> str:
        by = "sum by (container_name)"
        return f"100 * {by} ({used}) / ({by} ({limit}) or {by} ({request}))"

    return {
        "up": (
            f'sum by (k8s_deployment_name) (k8s_deployment_available{{k8s_namespace_name="{NAMESPACE}"}})',
            "k8s_deployment_name",
        ),
        "cpu_percent": (
            ratio(
                f"rate(kubernetes_io:container_cpu_core_usage_time{{{ns}}}[5m])",
                f"kubernetes_io:container_cpu_limit_cores{{{ns}}}",
                f"kubernetes_io:container_cpu_request_cores{{{ns}}}",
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
        resp = await client.get(f"{_prom_base()}/query", params={"query": query})
        resp.raise_for_status()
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
        resp = await client.get(f"{_prom_base()}/query", params={"query": query})
        resp.raise_for_status()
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
        resp = await client.get(
            f"{_prom_base()}/query_range",
            params={"query": query, "start": end - minutes_back * 60, "end": end, "step": step},
        )
        resp.raise_for_status()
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


# --- health ------------------------------------------------------------------------------------------


def classify(health: dict[str, Any]) -> str:
    """healthy / warning / critical from the number of thresholds breached; critical when down."""
    if health.get("up") == 0:
        return "critical"
    breaches = sum(1 for m, limit in THRESHOLDS.items() if health.get(m, 0.0) >= limit)
    return "healthy" if breaches == 0 else "warning" if breaches == 1 else "critical"


def _health(service: str, values: dict[str, float | None]) -> dict[str, Any]:
    values = dict(values)
    up = values.pop("up", None)
    health: dict[str, Any] = {name: float(v) if v is not None else 0.0 for name, v in values.items()}
    health.update(service=service, up=(1 if up > 0 else 0) if up is not None else None)
    known = up is not None or any(v is not None for v in values.values())
    health["status"] = classify(health) if known else "unknown"
    return health


async def get_service_health(service: str) -> dict[str, Any]:
    """One service's health snapshot; the shape the console and agents use."""
    return _health(service, {name: await prom_query(q) for name, q in queries(service).items()})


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
    for metric, limit in THRESHOLDS.items():
        value = float(health.get(metric, 0.0))
        if value >= limit:
            # Latency over the S2 threshold is always critical: it is what users feel first.
            critical = value >= limit * 1.2 or metric == "response_time_ms"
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
        resp = await client.post("https://logging.googleapis.com/v2/entries:list", json=body)
        resp.raise_for_status()
        data = resp.json()
    return [_entry(e) for e in data.get("entries", [])]
