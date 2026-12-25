"""Drift of the detector's inputs and output (P4-T7): Evidently compares the latest hours of minutes with the
minutes the detector was trained on: the six features (per-service robust z-scores) and the anomaly score.

A drifted feature means the services behave differently from what the detector learned as normal (a new
release, a different load), so its false-alarm rate no longer holds: retrain. Runs as a pipeline step on the
candidate, and by hand on the deployed champion:

    python -m ml.drift [--dataset data/cache/dataset.json] [--models ml/models] [--hours 24] [--out DIR]
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from ml import dataset as D
from ml import evaluate
from ml.runtime import detector as R
from ml.runtime import features as F

DRIFT_SHARE = 0.5  # the report calls the data drifted when half the columns drift
MIN_ROWS = 60


def frame(det: R.Detector, rows: Sequence[dict[str, Any]]) -> Any:
    """One row per minute: the detector's features and its score, each service scored over its own history."""
    import pandas as pd

    by_service: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_service.setdefault(r["service"], []).append(r)
    records = []
    for service_rows in by_service.values():
        service_rows.sort(key=lambda r: r["ts"])
        scores = evaluate.score_matrix(det, service_rows)
        for r, score in zip(service_rows, scores, strict=True):
            records.append({**dict(zip(F.FEATURES, F.vector(r, det.baseline), strict=True)), "score": float(score)})
    return pd.DataFrame.from_records(records, columns=[*F.FEATURES, "score"])


def report(
    det: R.Detector, reference: Sequence[dict[str, Any]], current: Sequence[dict[str, Any]]
) -> tuple[dict[str, Any], Any]:
    """(summary, Evidently snapshot): which columns drifted and their p-values or distances."""
    from evidently import Report
    from evidently.presets import DataDriftPreset

    if len(reference) < MIN_ROWS or len(current) < MIN_ROWS:
        raise ValueError(f"too few minutes to compare: {len(reference)} reference, {len(current)} current")
    snapshot = Report([DataDriftPreset(drift_share=DRIFT_SHARE)]).run(frame(det, current), frame(det, reference))
    summary: dict[str, Any] = {"reference_minutes": len(reference), "current_minutes": len(current), "columns": {}}
    for metric in snapshot.dict()["metrics"]:
        config, value = metric.get("config", {}), metric.get("value")
        if config.get("type", "").endswith("DriftedColumnsCount"):
            summary["drifted_columns"] = int(value["count"])
            summary["drifted_share"] = round(float(value["share"]), 3)
        elif config.get("type", "").endswith("ValueDrift"):
            summary["columns"][config["column"]] = {
                "method": config.get("method"),
                "value": round(float(value), 6),
                "threshold": config.get("threshold"),
            }
    summary["dataset_drift"] = summary.get("drifted_share", 0.0) >= DRIFT_SHARE
    return summary, snapshot


def split_recent(ds: D.Dataset, hours: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Reference: the training minutes. Current: the minutes of the last ``hours`` hours of data that no recorded
    fault touched (normal and unlabelled ones): what normal looks like now. A fault run and its cascade are meant to
    look different, and in a data window they are most of the minutes; counted, they made every feature "drift"."""
    if not ds.rows:
        return [], []
    last = max(r["ts"] for r in ds.rows)
    current = [
        r
        for r in ds.rows
        if r["ts"] > last - timedelta(hours=hours) and not r["faulted"] and r["label"] in (None, "normal")
    ]
    return D.split(ds.rows).train, current


def run(dataset: Path, models: Path, hours: int, out: Path) -> dict[str, Any]:
    det = R.load(models / (models / "CHAMPION").read_text().strip())
    reference, current = split_recent(D.load(dataset), hours)
    summary, snapshot = report(det, reference, current)
    summary.update({"detector": det.name, "version": det.meta.get("version"), "hours": hours})
    out.mkdir(parents=True, exist_ok=True)
    snapshot.save_html(str(out / "drift.html"))
    (out / "drift.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.drift", description=__doc__.split("\n")[0])
    parser.add_argument("--dataset", type=Path, default=D.CACHE)
    parser.add_argument("--models", type=Path, default=Path(__file__).resolve().parent / "models")
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--out", type=Path, default=D.CACHE.parent / "drift")
    args = parser.parse_args(argv)
    print(json.dumps(run(args.dataset, args.models, args.hours, args.out), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
