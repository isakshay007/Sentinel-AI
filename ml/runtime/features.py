"""Detector features from the Watcher's health values (P4-T3). numpy only: the backend imports this (ADR-0009).

Each value is compared with that service's own normal: a robust z-score against the median and the scaled
median absolute deviation of its fault-free minutes, one-sided (only "worse" counts: lower latency is not an
incident) and clipped. Restarts and "down" are counted as they are. One global model can then score every
service, and a new service falls back to the pooled baseline.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

METRICS = ("cpu_percent", "memory_percent", "response_time_ms", "error_rate")
FEATURES = ("cpu_z", "memory_z", "latency_z", "error_z", "restarts", "down")
# The smallest spread treated as real, so a service that never moves does not alarm on noise.
FLOORS = {"cpu_percent": 2.0, "memory_percent": 2.0, "response_time_ms": 10.0, "error_rate": 0.01}
LATENCY_FLOOR_SHARE = 0.10  # or 10 % of the service's normal latency, whichever is larger
Z_CAP = 50.0
RESTART_CAP = 5.0
DEFAULT = "_default"

Baseline = dict[str, dict[str, tuple[float, float]]]  # service -> metric -> (median, scale)


def _scale(metric: str, median: float, mad: float) -> float:
    floor = FLOORS[metric]
    if metric == "response_time_ms":
        floor = max(floor, LATENCY_FLOOR_SHARE * median)
    return max(1.4826 * mad, floor)


def fit_baseline(rows: Sequence[Mapping[str, Any]]) -> Baseline:
    """Median and scale per service and metric from normal minutes; a pooled ``_default`` for unseen services."""
    by_service: dict[str, dict[str, list[float]]] = {}
    for r in rows:
        for m in METRICS:
            v = r.get(m)
            if v is not None and math.isfinite(float(v)):
                by_service.setdefault(r["service"], {}).setdefault(m, []).append(float(v))
                by_service.setdefault(DEFAULT, {}).setdefault(m, []).append(float(v))
    out: Baseline = {}
    for service, metrics in by_service.items():
        out[service] = {}
        for m, values in metrics.items():
            arr = np.asarray(values)
            med = float(np.median(arr))
            out[service][m] = (med, _scale(m, med, float(np.median(np.abs(arr - med)))))
    return out


def vector(row: Mapping[str, Any], baseline: Baseline) -> np.ndarray:
    """The six features of one service-minute."""
    own = baseline.get(row.get("service", ""), {})
    pooled = baseline.get(DEFAULT, {})
    out = np.zeros(len(FEATURES))
    for i, m in enumerate(METRICS):
        v = row.get(m)
        ref = own.get(m) or pooled.get(m)
        if v is None or ref is None or not math.isfinite(float(v)):
            continue  # no value (e.g. no CPU limit): no evidence either way
        med, scale = ref
        out[i] = min(max((float(v) - med) / scale, 0.0), Z_CAP)
    restarts = row.get("restarts")
    out[4] = min(max(float(restarts), 0.0), RESTART_CAP) if restarts is not None else 0.0
    up = row.get("up")
    out[5] = 1.0 if up is not None and float(up) == 0 else 0.0
    return out


def matrix(rows: Sequence[Mapping[str, Any]], baseline: Baseline) -> np.ndarray:
    return np.vstack([vector(r, baseline) for r in rows]) if rows else np.zeros((0, len(FEATURES)))


def baseline_to_json(baseline: Baseline) -> dict[str, dict[str, list[float]]]:
    return {s: {m: [med, sc] for m, (med, sc) in ms.items()} for s, ms in baseline.items()}


def baseline_from_json(data: Mapping[str, Mapping[str, Sequence[float]]]) -> Baseline:
    return {s: {m: (float(v[0]), float(v[1])) for m, v in ms.items()} for s, ms in data.items()}


def bound(metric: str, service: str, baseline: Baseline, z: float = 3.0) -> float | None:
    """The value at ``z`` spreads above normal: what the Signal reports as the metric's threshold."""
    ref = baseline.get(service, {}).get(metric) or baseline.get(DEFAULT, {}).get(metric)
    return None if ref is None else ref[0] + z * ref[1]
