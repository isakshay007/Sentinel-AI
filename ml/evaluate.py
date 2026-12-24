"""How well a detector finds the labelled faults, next to today's thresholds (P4-T3).

Both are scored on the same minutes:
- **detection**: a fault run counts as found when the faulted service alarms at least once between the inject
  and LAG after the recover; the delay is minutes from the inject to the first alarm;
- **false alarms**: alarm episodes (consecutive alarming minutes of one service) that start on a held-out normal
  minute, per 24 held-out service-hours. An alarm that began during a fault and outlasts it is the same episode,
  not a new false alarm (``slow_to_clear`` counts those that run past LAG into normal minutes).
The Watcher signals after two polls 15 s apart that see the same minute's values, so one alarming minute is one
signal here. A detector is scored as the Watcher runs it: a minute with no available replica (`up` = 0) alarms
as a fact, whatever the model says; ``model_only_detection_rate`` is the model alone.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from statistics import median
from typing import Any

import numpy as np

from ml import dataset as D
from ml.runtime import detector as R

Alarm = Callable[[str, list[dict[str, Any]]], list[bool]]  # service, its rows (time order) -> alarm per row


def detector_alarms(det: R.Detector, facts: bool = True) -> Alarm:
    def alarms(service: str, rows: list[dict[str, Any]]) -> list[bool]:
        histories = [_history(rows, i, det.window) for i in range(len(rows))]
        if not histories:
            return []
        alarming = det.alarms(det.windows(histories))
        return [bool(a) or (facts and _down(r)) for a, r in zip(alarming, rows, strict=True)]

    return alarms


def _down(row: dict[str, Any]) -> bool:
    """No available replica: the Watcher's liveness fact (from the Kubernetes API), not a model's call."""
    return row.get("up") is not None and float(row["up"]) == 0


def _history(rows: list[dict[str, Any]], i: int, window: int) -> list[dict[str, Any]]:
    """Row i and the rows of the window-1 minutes before it (what a range query at that minute returns)."""
    start = rows[i]["ts"].timestamp() - 60 * (window - 1)
    j = i
    while j > 0 and rows[j - 1]["ts"].timestamp() >= start:
        j -= 1
    return rows[j : i + 1]


def threshold_alarm(row: dict[str, Any]) -> bool:
    """Today's Watcher (backend.telemetry.check_anomalies) on one minute's values."""
    from backend import telemetry

    if _down(row):
        return True
    return any(
        row.get(m) is not None and float(row[m]) >= limit for m, limit in telemetry.thresholds(row["service"]).items()
    )


def threshold_alarms(service: str, rows: list[dict[str, Any]]) -> list[bool]:
    return [threshold_alarm(r) for r in rows]


def summarize(ds: D.Dataset, alarms: Alarm) -> dict[str, Any]:
    by_service = ds.by_service()
    alarm_at: dict[tuple[str, float], bool] = {}
    for service, rows in by_service.items():
        for r, a in zip(rows, alarms(service, rows), strict=True):
            alarm_at[(service, r["ts"].timestamp())] = a

    found: list[dict[str, Any]] = []
    for run in ds.runs:
        minutes = [r for r in by_service.get(run.target, []) if run.covers(r["ts"])]
        if not minutes:
            continue  # no metrics for that run (e.g. exported before the service had span metrics)
        first = next((r for r in minutes if alarm_at[(run.target, r["ts"].timestamp())]), None)
        delay = max((first["ts"] - run.start).total_seconds() / 60, 0.0) if first else None
        found.append({"run": run.key, "category": run.category, "source": run.source, "delay": delay})

    test = D.split(ds.rows).test
    held_out = {(r["service"], r["ts"].timestamp()) for r in test}
    episodes = slow_to_clear = 0
    for service, rows in by_service.items():
        last_alarm: float | None = None  # time of the episode's latest alarming minute
        from_fault = counted = False  # the episode began on a fault's minute; its tail was counted
        for r in rows:
            t = r["ts"].timestamp()
            if not alarm_at[(service, t)]:
                last_alarm = None
                continue
            if last_alarm is not None and t - last_alarm <= 60:  # the same episode goes on
                if from_fault and not counted and (service, t) in held_out:
                    slow_to_clear += 1
                    counted = True
            else:  # a new episode
                from_fault = r["label"] not in (None, "normal")
                counted = False
                episodes += (service, t) in held_out
            last_alarm = t

    detected = [f for f in found if f["delay"] is not None]
    by_category: dict[str, list[int]] = {}
    for f in found:
        c = by_category.setdefault(f["category"], [0, 0])
        c[0] += f["delay"] is not None
        c[1] += 1
    return {
        "runs": len(found),
        "detected": len(detected),
        "detection_rate": round(len(detected) / len(found), 3) if found else None,
        "median_delay_min": round(median(f["delay"] for f in detected), 1) if detected else None,
        "by_category": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_category.items())},
        "test_normal_minutes": len(test),
        "false_alarms_per_day": round(episodes / (len(test) / 1440), 2) if test else None,
        "false_alarm_episodes": episodes,
        "slow_to_clear": slow_to_clear,
    }


def report(det: R.Detector, ds: D.Dataset) -> dict[str, Any]:
    out = summarize(ds, detector_alarms(det))
    out["model_only_detection_rate"] = summarize(ds, detector_alarms(det, facts=False))["detection_rate"]
    return out


def report_thresholds(ds: D.Dataset) -> dict[str, Any]:
    return summarize(ds, threshold_alarms)


def score_matrix(det: R.Detector, rows: Sequence[dict[str, Any]]) -> np.ndarray:
    """Scores of each row of one service (time order), as the Watcher would compute them."""
    rows = list(rows)
    return det.scores(det.windows([_history(rows, i, det.window) for i in range(len(rows))]))
