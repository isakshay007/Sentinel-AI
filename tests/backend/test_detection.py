"""P4-T3: the Watcher's detection is the champion ML detector (backend/detection.py)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from backend import detection

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


def minute(service: str, **values: Any) -> dict[str, Any]:
    base = {
        "up": 1.0,
        "cpu_percent": 20.0,
        "memory_percent": 20.0,
        "response_time_ms": 100.0,
        "error_rate": 0.0,
        "restarts": 0.0,
    }
    return {"ts": NOW, "service": service, **base, **values}


async def test_a_calm_service_is_not_an_anomaly(champion: dict[str, list[dict]]) -> None:
    champion["rows"] = [minute("cart")]
    assert await detection.check("cart") is None


async def test_a_slow_service_is_an_anomaly_in_the_signal_shape(champion: dict[str, list[dict]]) -> None:
    champion["rows"] = [minute("cart"), minute("payment", response_time_ms=900.0)]
    out = await detection.check("payment")
    assert out is not None
    assert out["service"] == "payment" and out["worst_severity"] == "warning"
    assert [a["metric"] for a in out["anomalies"]] == ["response_time_ms"]
    assert out["anomalies"][0]["threshold"] == pytest.approx(130.0)  # normal + 3 spreads
    assert out["detection_metrics"]["response_time_ms"] == 900.0
    assert out["detector"]["name"] == "tiny" and out["detector"]["score"] > out["detector"]["threshold"]


async def test_a_service_without_minutes_is_not_judged(champion: dict[str, list[dict]]) -> None:
    champion["rows"] = [minute("cart")]
    assert await detection.check("payment") is None
    assert await detection.assess("payment") is None


async def test_minutes_are_fetched_once_per_cache_period(champion: dict[str, list[dict]], monkeypatch) -> None:
    calls: list[int] = []

    async def counted(start, end):
        calls.append(1)
        return [minute("cart"), minute("payment")]

    monkeypatch.setattr("ml.export.metric_rows", counted)
    for service in ("cart", "payment", "cart"):
        await detection.check(service)
    assert len(calls) == 1


def test_the_champion_file_names_the_detector(champion: dict[str, list[dict]]) -> None:
    det = detection.champion()
    assert det.name == "tiny" and det.window == 1 and det.limit("up", "x") == 1.0
