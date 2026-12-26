"""Whether a recorded fault showed in any metric at all (P5-T2).

Some faults do nothing measurable: the demo has little traffic, and a lost packet is sent again. No system can
notice those from metrics, so rates are reported over all faults and over the visible ones. The rule looks only at
the recording, never at a system's answer, and was fixed before any system was scored.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from backend.telemetry import SERVICES
from evaluation.scenarios import BY_ID

FACTOR = 1.5  # times the metric's normal, plus its floor
FLOORS = {"cpu_percent": 10.0, "memory_percent": 10.0, "response_time_ms": 50.0, "error_rate": 0.01, "restarts": 0.5}
MINUTES = 2
NORMAL = timedelta(minutes=30)
SETTLE = timedelta(minutes=1)  # a rate over the last minutes needs one to move


def minutes_of(recording: dict[str, Any]) -> dict[str, dict[datetime, dict[str, Any]]]:
    """service -> minute -> its final values (a minute is recorded again when a late sample corrects it)."""
    out: dict[str, dict[datetime, dict[str, Any]]] = {}
    for r in sorted(recording["rows"], key=lambda r: r["seen"]):
        out.setdefault(r["service"], {})[datetime.fromisoformat(r["ts"])] = r
    return out


def signs(recording: dict[str, Any], services: Iterable[str]) -> dict[str, list[str]]:
    """service -> the metrics that left their normal between inject and recover."""
    inject = datetime.fromisoformat(recording["times"]["inject"])
    recover = datetime.fromisoformat(recording["times"]["recover"])
    found: dict[str, list[str]] = {}
    for service, minutes in minutes_of(recording).items():
        if service not in services:
            continue
        before = [r for t, r in minutes.items() if inject - NORMAL <= t < inject]
        during = [r for t, r in sorted(minutes.items()) if inject + SETTLE <= t < recover]
        moved = []
        if sum(r.get("up") == 0 for r in during):
            moved.append("up")
        for metric, floor in FLOORS.items():
            normal = [r[metric] for r in before if r.get(metric) is not None]
            level = median(normal) if normal else 0.0
            high = sum(r[metric] > FACTOR * level + floor for r in during if r.get(metric) is not None)
            silent = (
                metric == "response_time_ms"
                and len(normal) >= 0.8 * len(before) > 0
                and sum(r.get(metric) is None for r in during) >= MINUTES
            )
            if high >= MINUTES or silent:
                moved.append(metric)
        if moved:
            found[service] = moved
    return found


def visible(recording: dict[str, Any]) -> bool:
    """Whether the scenario's fault showed on its target or anything that depends on it. A healthy scenario has no
    target, so any service counts: a harmless rollout can still fail requests for a minute or two."""
    s = BY_ID[recording["scenario"]]
    return bool(signs(recording, SERVICES if s.healthy else s.detects))
