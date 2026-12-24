"""A trained anomaly detector as the Watcher uses it (P4-T3): load an artifact directory, score a service's last
minutes, say which metrics moved. numpy only (ADR-0009).

An artifact directory holds ``meta.json`` (name, kind, version, threshold, window, training facts),
``baseline.json`` (per-service normals) and ``model.npz`` (arrays, loaded with ``allow_pickle=False``).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ml.runtime import features as F
from ml.runtime.iforest import IsolationForest
from ml.runtime.lstm import LSTMAutoencoder

# Feature → the health metric it comes from (the Signal reports metrics, the Diagnostician reads them).
METRIC_OF = {
    "cpu_z": "cpu_percent",
    "memory_z": "memory_percent",
    "latency_z": "response_time_ms",
    "error_z": "error_rate",
    "restarts": "restarts",
    "down": "up",
}
REPORT_Z = 3.0  # a z-feature at least this high is reported as a moved metric


@dataclass
class Verdict:
    """The model's score, and the evidence: an alarm needs both. The score says the service's recent minutes are
    unlike its normal ones; at least one metric past its own normal range (REPORT_Z spreads, a restart, down)
    says what moved. Found on the first live run: a steady, harmless offset (memory 2 spreads up after a pod
    restart) scored over an LSTM threshold set on near-perfect normal windows, and raised incidents naming
    nothing."""

    score: float
    threshold: float
    contributions: dict[str, float] = field(default_factory=dict)  # feature -> its value at the last minute

    @property
    def evidence(self) -> bool:
        return any(_moved(f, v) for f, v in self.contributions.items())

    @property
    def anomalous(self) -> bool:
        return self.score >= self.threshold and self.evidence


@dataclass
class Detector:
    meta: dict[str, Any]
    baseline: F.Baseline
    model: IsolationForest | LSTMAutoencoder

    @property
    def name(self) -> str:
        return str(self.meta.get("name", "detector"))

    @property
    def window(self) -> int:
        return int(self.meta.get("window", 1))

    @property
    def threshold(self) -> float:
        return float(self.meta["threshold"])

    def windows(self, histories: Sequence[Sequence[Mapping[str, Any]]]) -> np.ndarray:
        """(services, window, features) from each service's minutes, oldest first; short histories are padded
        with their oldest minute (a service that just appeared)."""
        out = np.zeros((len(histories), self.window, len(F.FEATURES)))
        for i, rows in enumerate(histories):
            vecs = [F.vector(r, self.baseline) for r in list(rows)[-self.window :]] or [np.zeros(len(F.FEATURES))]
            vecs = [vecs[0]] * (self.window - len(vecs)) + vecs
            out[i] = np.vstack(vecs)
        return out

    def scores(self, x: np.ndarray) -> np.ndarray:
        """Anomaly score of each window (higher is more anomalous)."""
        if isinstance(self.model, IsolationForest):
            return self.model.anomaly_score(x[:, -1])
        return self.model.anomaly_score(x)

    def score(self, history: Sequence[Mapping[str, Any]]) -> Verdict:
        """One service: its minutes, oldest first."""
        x = self.windows([history])
        contributions = {f: float(x[0, -1, i]) for i, f in enumerate(F.FEATURES)}
        return Verdict(float(self.scores(x)[0]), self.threshold, contributions)

    def alarms(self, x: np.ndarray) -> np.ndarray:
        """Whether each window alarms, as ``score(...).anomalous`` would say: score over the threshold and a metric
        past its normal range at the last minute. The evaluation counts exactly what the Watcher acts on."""
        last = x[:, -1]
        evidence = np.zeros(len(x), dtype=bool)
        for i, f in enumerate(F.FEATURES):
            evidence |= np.array([_moved(f, float(v)) for v in last[:, i]], dtype=bool)
        return (self.scores(x) >= self.threshold) & evidence

    def anomalies(self, row: Mapping[str, Any], verdict: Verdict) -> list[dict[str, Any]]:
        """The metrics that moved, as the Signal lists them: metric, value, threshold (normal + 3 spreads), severity."""
        service = str(row.get("service", ""))
        moved = [f for f, v in verdict.contributions.items() if _moved(f, v)]
        out = []
        for f in moved:
            metric = METRIC_OF[f]
            value = row.get(metric)
            critical = f in ("down", "restarts") or verdict.score >= 1.5 * verdict.threshold
            out.append(
                {
                    "metric": metric,
                    "value": float(value) if value is not None else None,
                    "threshold": self.limit(metric, service),
                    "severity": "critical" if critical else "warning",
                    "detector": self.name,
                    "score": round(verdict.score, 4),
                }
            )
        return out

    def limit(self, metric: str, service: str) -> float | None:
        """Where a metric starts to count as moved for this service: normal + 3 spreads; 1 for up, 0.5 restarts."""
        if metric == "up":
            return 1.0
        if metric == "restarts":
            return 0.5
        if metric not in F.METRICS:
            return None
        return F.bound(metric, service, self.baseline, REPORT_Z)


def _moved(feature: str, value: float) -> bool:
    if feature == "down":
        return value >= 1.0
    if feature == "restarts":
        return value >= 0.5
    return value >= REPORT_Z


def save(directory: Path, meta: Mapping[str, Any], baseline: F.Baseline, arrays: Mapping[str, np.ndarray]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "meta.json").write_text(json.dumps(dict(meta), indent=2, sort_keys=True) + "\n")
    (directory / "baseline.json").write_text(json.dumps(F.baseline_to_json(baseline), indent=1, sort_keys=True) + "\n")
    save_arrays(directory / "model.npz", arrays)


def save_arrays(path: Path, arrays: Mapping[str, np.ndarray]) -> None:
    """Compressed .npz of plain arrays (numpy's stubs type ``**kwds`` as its own flags, hence the Any)."""
    savez: Any = np.savez_compressed
    savez(path, **dict(arrays))


def load(directory: Path) -> Detector:
    meta = json.loads((directory / "meta.json").read_text())
    baseline = F.baseline_from_json(json.loads((directory / "baseline.json").read_text()))
    with np.load(directory / "model.npz", allow_pickle=False) as data:
        arrays = {k: data[k] for k in data.files}
    model: IsolationForest | LSTMAutoencoder
    if meta["kind"] == "iforest":
        model = IsolationForest.from_arrays(arrays)
    elif meta["kind"] == "lstm":
        model = LSTMAutoencoder.from_arrays(arrays)
    else:
        raise ValueError(f"unknown detector kind {meta['kind']!r}")
    return Detector(meta, baseline, model)
