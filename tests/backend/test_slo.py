"""Sentinel's own service levels: what is counted as good, and that an objective has a metric from the first minute."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from backend import slo


class Read:
    def __init__(self, reader: InMemoryMetricReader) -> None:
        self.reader = reader

    def __call__(self, name: str) -> dict[str, float]:
        """The counter's value per answer."""
        data = self.reader.get_metrics_data()
        assert data is not None
        [m] = [m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics if m.name == name]
        label = slo.COUNTERS[name][0]
        return {str((p.attributes or {})[label]): p.value for p in m.data.data_points}  # type: ignore[union-attr]


@pytest.fixture
def read() -> Iterator[Read]:
    reader = InMemoryMetricReader()
    assert slo.start(reader)
    yield Read(reader)
    slo.stop()


def test_every_objective_has_its_metric_before_anything_happened(read: Read) -> None:
    assert {n: read(n) for n in slo.COUNTERS} == {n: {"true": 0, "false": 0} for n in slo.COUNTERS}


def test_in_time_is_measured_from_the_first_bad_minute(read: Read) -> None:
    now = datetime.now(UTC)
    slo.detected(now - timedelta(seconds=90))
    slo.detected((now - timedelta(seconds=400)).replace(tzinfo=None))  # the database's naive UTC
    slo.diagnosed(130)
    slo.diagnosed(181)
    assert read("sentinel_detections") == {"true": 1, "false": 1}
    assert read("sentinel_diagnoses") == {"true": 1, "false": 1}


def test_only_the_apis_own_errors_count_and_probes_do_not(read: Read) -> None:
    from fastapi import FastAPI, HTTPException

    app = FastAPI()
    app.middleware("http")(slo.middleware)

    @app.get("/api/{what}")
    def answer(what: str) -> dict[str, str]:
        if what == "broken":
            raise RuntimeError("database gone")
        if what != "incidents":
            raise HTTPException(404)
        return {}

    client = TestClient(app, raise_server_exceptions=False)
    for path in ("/api/incidents", "/api/nothing", "/api/broken", "/health", "/health/ready"):
        client.get(path)
    assert read("sentinel_http_requests") == {"true": 2, "false": 1}


def test_nothing_is_counted_without_an_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slo.tracing, "ENDPOINT", "")
    assert slo.start() is False
    slo.polled(True)  # no error either
