"""Did the fault show? Decided from the recording alone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from evaluation import visibility as V

T0 = datetime(2027, 1, 1, 12, tzinfo=UTC)


def recording(scenario: str = "delay-cart-300ms", **during: Any) -> dict[str, Any]:
    """Forty minutes of a calm cart and ad; ``during`` changes the cart's values from minute 32 to 36."""
    rows = []
    for m in range(40):
        for service in ("cart", "ad"):
            values = {"up": 1.0, "memory_percent": 40.0, "response_time_ms": 5.0, "error_rate": None}
            if service == "cart" and 32 <= m < 36:
                values |= during
            ts = T0 + timedelta(minutes=m)
            rows.append(
                {"seen": (ts + timedelta(minutes=1)).isoformat(), "ts": ts.isoformat(), "service": service, **values}
            )
    times = {"inject": T0 + timedelta(minutes=30), "recover": T0 + timedelta(minutes=37)}
    return {"scenario": scenario, "rows": rows, "times": {k: t.isoformat() for k, t in times.items()}}


def test_calm_is_invisible() -> None:
    assert not V.visible(recording())
    assert not V.visible(recording(response_time_ms=40.0))  # under the floor


def test_a_metric_far_from_its_normal_is_visible() -> None:
    assert V.signs(recording(response_time_ms=300.0), ["cart"]) == {"cart": ["response_time_ms"]}
    assert V.visible(recording(error_rate=0.05))
    assert V.visible(recording(up=0.0))


def test_a_service_that_goes_silent_is_visible() -> None:
    assert V.signs(recording(response_time_ms=None), ["cart"]) == {"cart": ["response_time_ms"]}


def test_only_the_target_and_what_depends_on_it_count() -> None:
    assert not V.visible(recording("delay-ad-1000ms", response_time_ms=300.0))


def test_a_healthy_scenario_is_quiet_only_if_every_service_is() -> None:
    assert not V.visible(recording("healthy-1"))
    assert V.visible(recording("harmless-deploy-ad", error_rate=0.05))


def test_a_corrected_minute_counts_with_its_final_value() -> None:
    rec = recording(response_time_ms=300.0)
    late = [
        {**r, "seen": "2027-01-01T13:00:00+00:00", "response_time_ms": 5.0}
        for r in rec["rows"]
        if r["service"] == "cart"
    ]
    assert not V.visible({**rec, "rows": rec["rows"] + late})
