"""Sentinel's own service levels (P6-T2, docs/v2/slo.md): is it looking, how fast it notices, how fast it diagnoses, and
does its API answer.

Every objective is a share of good events, so each is one counter with a yes/no label, and "95% within 180 seconds" is the
same statement as "p95 is at most 180 seconds". Counters begin at zero for both answers: Cloud Monitoring refuses an
objective on a metric that does not exist, and an incident may be days away. The histograms beside them are for people.

Sent over the same OTLP endpoint as the traces, every minute; off without one.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from opentelemetry.metrics import Counter, Histogram
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View

from backend import tracing

logger = logging.getLogger(__name__)

DETECT_WITHIN_S = 180.0  # from the first bad minute to the incident
DIAGNOSE_WITHIN_S = 180.0  # from the incident to its first diagnosis, the 120 s of watching (ADR-0011) included
EXPORT_SECONDS = 60
BUCKETS = (15.0, 30.0, 60.0, 90.0, 120.0, 150.0, 180.0, 240.0, 300.0, 600.0)
COUNTERS = {  # name -> its yes/no label, what it counts
    "sentinel_polls": (
        "complete",
        "polls of the Watcher; complete: telemetry was read and the detector could judge it",
    ),
    "sentinel_detections": (
        "in_time",
        f"incidents opened; in time: within {DETECT_WITHIN_S:.0f} s of the first bad minute",
    ),
    "sentinel_diagnoses": ("in_time", f"first diagnoses; in time: within {DIAGNOSE_WITHIN_S:.0f} s of the incident"),
    "sentinel_http_requests": ("ok", "API requests; ok: not a server error"),
    "sentinel_model_calls": ("answered", "chat and embedding calls to the model provider"),  # no objective, an alert
}

_tally: dict[str, dict[bool, int]] = {name: {True: 0, False: 0} for name in COUNTERS}  # this process, since it began
_provider: MeterProvider | None = None
_counters: dict[str, Counter] = {}
_detect: Histogram | None = None
_diagnose: Histogram | None = None


def start(reader: MetricReader | None = None) -> bool:
    """Begin counting if there is somewhere to send it."""
    global _provider, _detect, _diagnose
    if reader is None:
        if not tracing.ENDPOINT:
            return False
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        exporter = OTLPMetricExporter(endpoint=f"{tracing.ENDPOINT}/v1/metrics", session=tracing.session(), timeout=10)
        reader = PeriodicExportingMetricReader(exporter, export_interval_millis=EXPORT_SECONDS * 1000)
    views = [View(instrument_name="sentinel_*_seconds", aggregation=ExplicitBucketHistogramAggregation(BUCKETS))]
    _provider = MeterProvider([reader], resource=tracing.resource(), views=views)
    meter = _provider.get_meter("sentinel")
    for name, (label, what) in COUNTERS.items():
        _counters[name] = meter.create_counter(name, description=what)
        for answer in ("true", "false"):
            _counters[name].add(0, {label: answer, "version": tracing.VERSION})
    _detect = meter.create_histogram("sentinel_detection_seconds", description="first bad minute to incident")
    _diagnose = meter.create_histogram("sentinel_diagnosis_seconds", description="incident to first diagnosis")
    return True


def stop() -> None:
    global _provider, _detect, _diagnose
    if _provider is not None:
        _provider.shutdown()
    _provider = _detect = _diagnose = None
    _counters.clear()


def tally() -> dict[str, dict[str, int]]:
    """This instance's own counts since it began, endpoint or not: what a canary is judged by."""
    return {name: {"good": n[True], "bad": n[False]} for name, n in _tally.items()}


def _count(name: str, good: bool) -> None:
    _tally[name][good] += 1
    if counter := _counters.get(name):
        counter.add(1, {COUNTERS[name][0]: str(good).lower(), "version": tracing.VERSION})


def polled(complete: bool) -> None:
    _count("sentinel_polls", complete)


def detected(first_bad: datetime) -> None:
    """An incident was opened; ``first_bad``: the first minute the detector called bad, or when a service was found down."""
    at = first_bad if first_bad.tzinfo else first_bad.replace(tzinfo=UTC)
    took = max(0.0, (datetime.now(UTC) - at).total_seconds())
    _count("sentinel_detections", took <= DETECT_WITHIN_S)
    if _detect is not None:
        _detect.record(took, {"version": tracing.VERSION})


def diagnosed(took: float) -> None:
    _count("sentinel_diagnoses", took <= DIAGNOSE_WITHIN_S)
    if _diagnose is not None:
        _diagnose.record(took, {"version": tracing.VERSION})


def model_called(answered: bool) -> None:
    _count("sentinel_model_calls", answered)


async def middleware(request: Any, call_next: Any) -> Any:
    """Counts what the API answered. Kubernetes' probes are not requests of a user."""
    if request.url.path.startswith("/health"):
        return await call_next(request)
    try:
        response = await call_next(request)
    except Exception:
        _count("sentinel_http_requests", False)
        raise
    _count("sentinel_http_requests", response.status_code < 500)
    return response
